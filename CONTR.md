# Полная спецификация API-контрактов `youit-edu.ru`

> **Дата актуализации:** 2026-11-27 08:13 UTC  
> **Стенд:** `https://youit-edu.ru`  
> **Источники:** Статический разбор всех JS-бандлов (`index.pretty.js`, 202 файла `assets_all/`, 74 файла `chunks/`) + санитизированные логи динамического краулинга Chromium/Selenium (42 прогона под ролью `student`).  
> **Безопасность:** Все JWT, cookies и персональные данные удалены/маскированы.

---
## 1. Архитектура и сетевой стек

### 1.1 Клиенты и базовые URL
| Клиент JS | Сервис | Базовый URL | Таймаут | `withCredentials` | Интерцепторы |
|---|---|---|---|---|---|
| `ae` (`cc`, `fu`) | **Main API** | `/api` (`https://youit-edu.ru/api`) | 30 000 мс | `true` | `X2` (epoch abort) + `401` single-flight refresh |
| `s` (`money-S5Br3qkU.js` ← `jie`/`f5`) | **Billing / Payments** | `zM ?? /api` (сейчас `/api`) | 30 000 мс | `true` | `X2` (без `401` refresh) |
| `dt` | **Chat API** | `UM ?? /api/chat-api` (`/api/chat-api`) | 30 000 мс | `true` | `X2` (без `401` refresh) |
| `nu` | **Notifications API** | `/notifications-api` | 30 000 мс | `true` | `X2` (без `401` refresh) |
| `fetch` (SSE) | **Streams** | `/notifications-api/notifications/stream`, `/api/contests/{id}/submissions/stream` | — | `credentials: "include"` | Ручной `ReadableStream` + `TextDecoder`, реконнект |
| `navigator.sendBeacon` / `fetch` | **Client Telemetry** | `/api/client-errors` | — | `credentials: "same-origin"` | Keepalive POST JSON |
| `Centrifuge` (`Jh`) | **Realtime WS** | `wss://youit-edu.ru/connection/websocket` | ping 25 с | Token JWT из `realtime/session` | Авто-реконнект и refresh токенов WS |
| `fetch` (presigned) | **External S3** | `<presigned.url>` | — | — | `POST` `FormData(fields + file)` без credentials |

### 1.2 Аутентификация, cookies и интерцепторы
- **Cookies сессии:** `access_token` и `refresh_token` (JWT HS256, `httpOnly: true`, `secure: true`; в Firefox `moz_cookies` зафиксирован `sameSite=0`, то есть `None`, `path=/`, `domain=youit-edu.ru`).
- **JWT payload приложения:** `sub`, `role`, `rv`, `iat`, `sid`, `jti`, `exp`.
- **Логин (`POST /api/auth/login`):** передаёт `application/x-www-form-urlencoded` поля `username`, `password`, `remember_me`. Может вернуть `200` (объект сессии `{user_id, roles, active_role, role_selection_required}`) или `202` (`{challenge_id, message}`).
- **Разделение интерцепторов (критично для прокси):**
  1. **`X2` (`index.pretty.js:19614–19639`):** Применяется ко всем 4 клиентам Axios (`ae`, `s/jie`, `dt`, `nu`). Отслеживает `authContextEpoch` (`ch`) и глобальный `AbortController` (`Dg`). Если `Z2 === true` (переход состояния авторизации) и у конфига запроса **не** задано внутреннее свойство Axios `allowDuringAuthTransition: true` (`V0`), запрос прерывается локально до отправки (это **не** HTTP-заголовок).
  2. **`401` Single-Flight Refresh (`index.pretty.js:19664–19683`):** Навешен **только** на клиент `ae` (Main API). Перехватывает `401`, если не выставлен `skipAuthRefresh`, нет `_retry` и URL не входит в исключения `GM` (`/auth/login`, `/auth/refresh_token`, `/auth/logout`, `/auth/password-reset/*`). Ставит параллельные запросы в очередь `Wc`, вызывает `POST /api/auth/refresh_token` (`allowDuringAuthTransition: true`) и повторяет запросы. На `dt`, `nu` и `money` (`s`) авто-рефреш отсутствует.
  3. **Сетевая ошибка на `GET /api/users/me` (`!e.response`):** Инициирует сброс сессии (`Pg()`).

### 1.3 Realtime WebSocket протокол (Centrifugo v5.4.9)
1. **Инициализация:** `GET /api/chat-api/chat/realtime/session` → `{transport_mode, centrifugo_ws_url, centrifugo_channel: "chat:user:{id}", centrifugo_connection_token, centrifugo_subscription_token, token_expires_at, features}`.
2. **Handshake:** `{"connect":{"token":"<JWT>","name":"js"},"id":1}` → `{"id":1,"connect":{"client":"<UUID>","version":"5.4.9","expires":true,"ttl":3600,"ping":25,"pong":true}}`.
3. **Подписка:** `{"subscribe":{"channel":"chat:user:<id>","token":"<JWT>","flag":1},"id":2}` → `{"id":2,"subscribe":{"expires":true,"ttl":3600}}`.
4. **Heartbeat:** клиент и сервер обмениваются пустыми кадрами `{}` каждые 25 с.
5. **Поддерживаемые события в `Wse` (`index.pretty.js:63116–63170`):**
   - `message_created` (`t.message`, опционально `t.conversation`)
   - `message_updated` (`t.message`, опционально `t.conversation`)
   - `message_deleted` (`t.message`, опционально `t.conversation`)
   - `conversation_updated` (`t.conversation`)
   - `read_updated` (`conversation_id`, `user_id`, `last_read_message_id`; подтверждено Live)
   - `thread_updated` (`conversation_id`, `root_message_id`, `thread`)
   - `thread_read_updated` (`conversation_id`, `root_message_id`, `unread_count`, `conversation_thread_unread_count`)
   - `reactions_updated` (`conversation_id`, `message_id`, `reactions`, `actor_user_id`)

### 1.4 Server-Sent Events (SSE)
- **`GET /notifications-api/notifications/stream`:** `fetch` с `credentials: "include"`, событие `event: unread_count_updated`, payload `{"unread_count": <int>}`, реконнект 3000 мс.
- **`GET /api/contests/{contestId}/submissions/stream?submission_id={id}`:** `fetch` с `credentials: "include"`, событие `event: submission_status_updated`, payload `{"submission_id": ..., "submission": ...}`.

---
## 2. Контракты API по доменам (все 423 эндпоинта)

### 2.1 Авторизация и сессии (`auth`) (10)

#### `POST` `/api/auth/login` [Статический контракт]
**Сервис:** `Main` (`axios`) · **Content-Type:** `application/x-www-form-urlencoded` · **Headers:** `Content-Type`  
Вход. `Content-Type: application/x-www-form-urlencoded` (`username`, `password`, `remember_me`). Возвращает `200` (сессия) или `202` (`{challenge_id, message}` при необходимости подтверждения).  
**Сигнатура в бандле:** `t, { allowDuringAuthTransition: !0, headers: { "Content-Type": "application/x-www-form-urlencoded" } }`  

#### `POST` `/api/auth/logout` [Статический контракт]
**Сервис:** `Main` (`axios`)  
Выход (`allowDuringAuthTransition: true`), инвалидирует серверные cookie.  
**Сигнатура в бандле:** `void 0, { allowDuringAuthTransition: !0 }`  

#### `POST` `/api/auth/password-reset/confirm` [Статический контракт]
**Сервис:** `Main` (`axios`)  
Подтверждение сброса пароля (`{email, code, new_password}`).  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/auth/password-reset/request` [Статический контракт]
**Сервис:** `Main` (`axios`)  
Запрос кода сброса пароля (`{email}`).  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/auth/refresh_token` [Проверено Live: 401]
**Сервис:** `Main` (`axios`)  
Single-flight обновление `access_token` через httpOnly cookie `refresh_token` (`allowDuringAuthTransition: true`).  
**Сигнатура в бандле:** `void 0, { allowDuringAuthTransition: !0 }`  
<details><summary><b>Live ответ (401) — схема и пример (из confirm_registration.json)</b></summary>

**Структура:**
```json
{
  "error_code": "str",
  "message": "str"
}
```
**Образец (санитизирован):**
```json
{
  "error_code": "UNAUTHORIZED",
  "message": "Отсутствует refresh-токен"
}
```
</details>

#### `GET` `/api/auth/session` [Проверено Live: 200, 401]
**Сервис:** `Main` (`axios`) · **JS:** `getRoleSession`  
Текущая сессия и активная роль (`{user_id, roles, active_role, role_selection_required, message}`).  
**Сигнатура в бандле:** `V0`  
<details><summary><b>Live ответ (200) — схема и пример (из camps.json)</b></summary>

**Структура:**
```json
{
  "message": "str",
  "active_role": "str",
  "roles": [
    "str"
  ],
  "role_selection_required": "bool",
  "user_id": "int"
}
```
**Образец (санитизирован):**
```json
{
  "message": "ok",
  "active_role": "student",
  "roles": [
    "student"
  ],
  "role_selection_required": false,
  "user_id": 103
}
```
</details>

#### `GET` `/api/auth/sessions` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getSessions`  
Список активных сессий пользователя (устройство, браузер, ОС, IP, `is_current`).  
<details><summary><b>Live ответ (200) — схема и пример (из profile_interactive.json)</b></summary>

**Структура:**
```json
[
  {
    "id": "int",
    "created_at": "str",
    "last_used_at": "str",
    "expires_at": "str",
    "ip_address": "str",
    "device_name": "str",
    "platform": "str",
    "device_type": "str",
    "browser_name": "str",
    "os_name": "str",
    "is_current": "bool"
  }
]
```
**Образец (санитизирован):**
```json
[
  {
    "id": 9314,
    "created_at": "2026-10-29T15:43:09.286386Z",
    "last_used_at": "2026-11-26T19:10:17.029547Z",
    "expires_at": "2026-11-28T15:43:10Z",
    "ip_address": "0.0.0.0",
    "device_name": "Linux PC",
    "platform": "linux",
    "device_type": "desktop",
    "browser_name": "Chrome",
    "os_name": "Linux",
    "is_current": true
  }
]
```
</details>

#### `DELETE` `/api/auth/sessions/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `revokeSession`  
Принудительное завершение сессии по ID.  

#### `POST` `/api/auth/switch-role` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `switchRole`  
Переключение активной роли (`{role}`).  
**Сигнатура в бандле:** `e, V0`  

#### `POST` `/api/auth/users/{e}/password-reset` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `resetPasswordByManager`  
Сброс пароля пользователя менеджером (`{new_password}`).  
**Сигнатура в бандле:** `{ new_password: t }`  

### 2.2 Пользователи, профиль и рекомендации (`users`) (44)

#### `POST` `/api/users` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createUser`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/users/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAllUsers`  
**Сигнатура в бандле:** `{ params: di(e, { removeEmptyString: !0 }), paramsSerializer: { indexes: null } }`  

#### `POST` `/api/users/bulk` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createUsersBulk`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/users/lookup-by-email` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `lookupUserByEmail`  
**Сигнатура в бандле:** `{ params: e }`  

#### `GET` `/api/users/manager-dashboard/new-students` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getNewStudents`  
**Сигнатура в бандле:** `{ params: { start: e } }`  

#### `GET` `/api/users/manager-dashboard/teacher-debts` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getTeacherDebts`  

#### `GET` `/api/users/me` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getMe, getSessionUser`  
Профиль текущего пользователя.  
<details><summary><b>Live ответ (200) — схема и пример (из camps.json)</b></summary>

**Структура:**
```json
{
  "first_name": "str",
  "last_name": "str",
  "username": "str",
  "patronymic": "str",
  "email": "str",
  "phone": "str",
  "phone2": "NoneType",
  "parent_full_name": "NoneType",
  "parent_phone": "NoneType",
  "email2": "NoneType",
  "gender": "NoneType",
  "city": "NoneType",
  "about": "NoneType",
  "birth_date": "NoneType",
  "telegram_nick": "NoneType",
  "role": "str",
  "weekly_workload_hours": "NoneType",
  "is_olympiad": "bool",
  "is_team_student": "bool",
  "work_schedule": [],
  "grade_levels": "NoneType",
  "student_class": "NoneType",
  "group_rate": "NoneType",
  "individual_rate": "NoneType",
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "first_name": "Имя",
  "last_name": "Фамилия",
  "username": "user_103",
  "patronymic": "Отчество",
  "email": "student@example.com",
  "phone": "+70000000000",
  "phone2": null,
  "parent_full_name": null,
  "parent_phone": null,
  "email2": null,
  "gender": null,
  "city": null,
  "about": null,
  "birth_date": null,
  "telegram_nick": null,
  "role": "student",
  "weekly_workload_hours": null,
  "is_olympiad": false,
  "is_team_student": false,
  "work_schedule": [],
  "grade_levels": null,
  "student_class": null,
  "group_rate": null,
  "individual_rate": null,
  "subject_interests": [],
  "subject_expectations": [],
  "parent_ids": [],
  "roles": [
    "student"
  ],
  "active_role": "student",
  "weekly_budget": null,
  "amocrm_profile_url": null,
  "id": 103,
  "is_active": true,
  "created_at": "2026-08-14T11:52:45.826994Z",
  "updated_at": null,
  "team_id": "103",
  "avatar_url": null,
  // ... [truncated]
```
</details>

#### `PATCH` `/api/users/me` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateProfilePatch`  
Частичное обновление профиля текущего пользователя.  
**Сигнатура в бандле:** `e`  

#### `PUT` `/api/users/me` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateProfile`  
Полное обновление профиля текущего пользователя.  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/users/me/children` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getMyChildren`  

#### `POST` `/api/users/me/password` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updatePassword`  
Смена пароля текущего пользователя.  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/users/register` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `register`  
Регистрация (`first_name`, `last_name`, `patronymic`, `email`, `phone`, `role`, `password`, `register_as_parent`). Может вернуть `202` с `challenge_id`.  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/users/register/confirm` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `registerConfirm`  
Подтверждение email при регистрации.  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/users/register/resend` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `resendConfirmRegistration`  
Повторная отправка кода регистрации (`{challenge_id}`).  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/users/statistics` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getStatistics`  

#### `GET` `/api/users/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getUserById`  

#### `PATCH` `/api/users/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateUserByIdPatch`  
**Сигнатура в бандле:** `t`  

#### `PUT` `/api/users/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateUserById`  
**Сигнатура в бандле:** `t`  

#### `DELETE` `/api/users/{e}/avatar` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteAvatarByUserId`  

#### `POST` `/api/users/{e}/avatar` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateAvatarByUserId` · **Content-Type:** `multipart/form-data` · **Headers:** `Content-Type`  
**Сигнатура в бандле:** `n, { headers: { "Content-Type": "multipart/form-data" } }`  

#### `PUT` `/api/users/{e}/children` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `replaceParentChildren`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/users/{e}/debts` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getDebts`  
Сводка задолженностей пользователя. Query: `debt_types[]=homework&debt_types[]=gradebook`.  
**Сигнатура в бандле:** `{ params: t }`  
**Query (пример Live):** `debt_types%5B%5D=homework&debt_types%5B%5D=gradebook`  
<details><summary><b>Live ответ (200) — схема и пример (из schedule.json)</b></summary>

**Структура:**
```json
{
  "total_debts": "int",
  "oldest_debt_at": "str",
  "report_debts": "int",
  "report_oldest_debt_at": "NoneType",
  "homework_debts": "int",
  "homework_oldest_debt_at": "str",
  "gradebook_debts": "int",
  "gradebook_oldest_debt_at": "NoneType",
  "items": [
    {
      "debt_type": "str",
      "count": "int",
      "oldest_debt_at": "str"
    }
  ]
}
```
**Образец (санитизирован):**
```json
{
  "total_debts": 6,
  "oldest_debt_at": "2026-09-20T15:45:00Z",
  "report_debts": 0,
  "report_oldest_debt_at": null,
  "homework_debts": 6,
  "homework_oldest_debt_at": "2026-09-20T15:45:00Z",
  "gradebook_debts": 0,
  "gradebook_oldest_debt_at": null,
  "items": [
    {
      "debt_type": "homework",
      "count": 6,
      "oldest_debt_at": "2026-09-20T15:45:00Z"
    },
    {
      "debt_type": "gradebook",
      "count": 0,
      "oldest_debt_at": null
    }
  ]
}
```
</details>

#### `GET` `/api/users/{e}/debts/items` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `listTeacherDebts`  
**Сигнатура в бандле:** `{ params: t, signal: n, paramsSerializer: { indexes: null } }`  

#### `GET` `/api/users/{e}/educations` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getUserEducations`  
Образовательные учреждения пользователя.  
<details><summary><b>Live ответ (200) — схема и пример (из profile_interactive.json)</b></summary>

**Структура:**
```json
[]
```
**Образец (санитизирован):**
```json
[]
```
</details>

#### `POST` `/api/users/{e}/educations` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createEducation`  
**Сигнатура в бандле:** `t`  

#### `DELETE` `/api/users/{e}/educations/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteEducation`  

#### `PUT` `/api/users/{e}/educations/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateEducation`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/users/{e}/groups` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getUserGroups`  
**Сигнатура в бандле:** `{ params: di(t, { removeEmptyString: !0 }), paramsSerializer: { indexes: null } }`  

#### `GET` `/api/users/{e}/preview` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getUserPreview`  

#### `PUT` `/api/users/{e}/roles` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `replaceRoles`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/users/{e}/subject-experiences` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getSubjectExperiences`  
**Сигнатура в бандле:** `{ params: di(t), paramsSerializer: { indexes: null } }`  

#### `POST` `/api/users/{e}/subject-experiences` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createSubjectExperience`  
**Сигнатура в бандле:** `t`  

#### `DELETE` `/api/users/{e}/subject-experiences/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteSubjectExperience`  

#### `PATCH` `/api/users/{e}/subject-experiences/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateSubjectExperience`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/users/{e}/task-analytics` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getStudentTaskAnalytics`  
**Сигнатура в бандле:** `{ params: t }`  

#### `GET` `/api/users/{n}/events/calendar` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getEventsCalendarByUserId`  
**Сигнатура в бандле:** `{ params: r, signal: t }`  

#### `GET` `/api/users/{s}/calendar` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonsCalendar, getUserSchedule`  
Расписание/календарь пользователя. Query: `month_offset`, `weekOffset`, `lesson_type`, `timezone`, `role`.  
**Сигнатура в бандле:** `{params:e}`  
**Query (пример Live):** `month_offset=-1&timezone=Europe%2FMoscow&role=student`  
<details><summary><b>Live ответ (200) — схема и пример (из lessons.json)</b></summary>

**Структура:**
```json
{
  "lessons": [
    {
      "date": "str",
      "lessons": [
        "..."
      ]
    }
  ],
  "pagination": {
    "has_prev": "bool",
    "has_next": "bool"
  },
  "filter_options": {
    "teachers": [
      {
        "id": "...",
        "name": "...",
        "avatar_url": "..."
      }
    ],
    "subjects": [
      {
        "id": "...",
        "name": "..."
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "lessons": [
    {
      "date": "2026-10-01",
      "lessons": [
        {
          "id": 906,
          "lesson_id": 906,
          "custom_title": null,
          "session_id": 768,
          "status": "completed",
          "type": "group",
          "name": "ОлПрактика lvl 4. Семестр I — 3. Частоты и множества",
          "course_name": "ОлПрактика lvl 4. Семестр I",
          "topic_name": "3. Частоты и множества",
          "description": null,
          "has_homework": true,
          "homework_is_debt": true,
          "has_gradebook": false,
          "gradebook_is_unfilled": false,
          "gradebook_is_debt": false,
          "gradebook_fill_status": null,
          "difficulty": null,
          "teacher_id": 1,
          "teacher": "Пользователь Пользователь",
          "student_name": null,
          "subjects": [
            {
              "subject_id": 1,
              "primary": true,
              "percentage": 100.0,
              "name": "Программирование"
            }
          ],
          "start_time": "2026-10-01T15:45:00Z",
          "end_time": "2026-10-01T17:15:00Z",
          "attendance": null,
          "early_access_enabled": false,
          "context": {
            "track_id": 76,
  // ... [truncated]
```
</details>

#### `GET` `/api/users/{s}/learning-tracks/overview` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getOverview`  
Обзор учебных треков (`?status=active`).  
**Сигнатура в бандле:** `{params:a}`  
**Query (пример Live):** `status=active`  
<details><summary><b>Live ответ (200) — схема и пример (из lessons.json)</b></summary>

**Структура:**
```json
[
  {
    "type": "str",
    "id": "int",
    "name": "str",
    "description": "str",
    "subjects": [
      {
        "id": "...",
        "name": "...",
        "color": "..."
      }
    ],
    "teacher": {
      "id": "int",
      "first_name": "str",
      "last_name": "str",
      "avatar_url": "NoneType"
    },
    "next_session": "NoneType",
    "has_homework": "bool",
    "difficulty": "NoneType"
  }
]
```
**Образец (санитизирован):**
```json
[
  {
    "type": "group",
    "id": 76,
    "name": "ОлПрактика lvl 4 v1 A",
    "description": "-",
    "subjects": [
      {
        "id": 1,
        "name": "Программирование",
        "color": "transparent"
      }
    ],
    "teacher": {
      "id": 1,
      "first_name": "Имя",
      "last_name": "Фамилия",
      "avatar_url": null
    },
    "next_session": null,
    "has_homework": false,
    "difficulty": null
  }
]
```
</details>

#### `GET` `/api/users/{s}/lessons` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getUserLessons`  

#### `GET` `/api/users/{t}/recommendations` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getRecommendations`  
**Сигнатура в бандле:** `{params:bt(s),paramsSerializer:{indexes:null}}`  

#### `POST` `/api/users/{t}/recommendations` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createRecommendation`  
**Сигнатура в бандле:** `s`  

#### `DELETE` `/api/users/{t}/recommendations/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteRecommendation`  

#### `PATCH` `/api/users/{t}/recommendations/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateRecommendation`  
**Сигнатура в бандле:** `a`  

#### `PATCH` `/api/users/{t}/recommendations/{s}/status` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateRecommendationStatus`  
**Сигнатура в бандле:** `a`  

### 2.3 Отсутствия и отпуска (`users/*/absences`) (8)

#### `GET` `/api/users/absences/all` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `list`  
**Сигнатура в бандле:** `{params:e,signal:t}`  

#### `GET` `/api/users/absences/calendar` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `calendar`  
**Сигнатура в бандле:** `{params:e,signal:t}`  

#### `GET` `/api/users/{e}/absences` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `listUserAbsences, own`  
**Сигнатура в бандле:** `{ params: t, signal: n }`  

#### `POST` `/api/users/{e}/absences` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createUserAbsence, save`  
**Сигнатура в бандле:** `t`  

#### `DELETE` `/api/users/{e}/absences/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `cancel`  

#### `GET` `/api/users/{e}/absences/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `get`  
**Сигнатура в бандле:** `{signal:s}`  

#### `PUT` `/api/users/{e}/absences/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `save`  
**Сигнатура в бандле:** `s`  

#### `PATCH` `/api/users/{e}/absences/{t}/status` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `decide`  
**Сигнатура в бандле:** `s`  

### 2.4 Учебные занятия и сессии (`lessons`, `lesson-sessions`, `lesson-copies`) (65)

#### `DELETE` `/api/lesson-copies/{s}/targets/{e}/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteLessonCopyTarget`  

#### `GET` `/api/lesson-sessions/{s}` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonSessionContext`  
Полный контекст сессии урока: `assignment`, `session`, метаданные урока, блоки/слайды.  
**Сигнатура в бандле:** `{signal:e}`  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_session_768_interactive.json)</b></summary>

**Структура:**
```json
{
  "assignment": {
    "id": "int",
    "owner_type": "str",
    "owner_id": "int",
    "lesson_id": "int",
    "source_lesson_id": "int",
    "position": "int",
    "status": "str",
    "is_direct": "bool",
    "course_ids": [],
    "sessions": [
      {
        "id": "...",
        "lesson_assignment_id": "...",
        "lesson_id": "...",
        "custom_title": "...",
        "group_id": "...",
        "individual_track_id": "...",
        "student_id": "...",
        "start_time": "...",
        "end_time": "...",
        "teacher_id": "...",
        "status": "..."
      }
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "assignment": {
    "id": 947,
    "owner_type": "group",
    "owner_id": 76,
    "lesson_id": 906,
    "source_lesson_id": 906,
    "position": 1,
    "status": "active",
    "is_direct": true,
    "course_ids": [],
    "sessions": [
      {
        "id": 768,
        "lesson_assignment_id": 947,
        "lesson_id": 906,
        "custom_title": null,
        "group_id": 76,
        "individual_track_id": null,
        "student_id": null,
        "start_time": "2026-10-01T15:45:00Z",
        "end_time": "2026-10-01T17:15:00Z",
        "teacher_id": 1,
        "status": "completed"
      }
    ]
  },
  "session": {
    "id": 768,
    "lesson_assignment_id": 947,
    "lesson_id": 906,
    "custom_title": null,
    "group_id": 76,
    "individual_track_id": null,
    "student_id": null,
    "start_time": "2026-10-01T15:45:00Z",
    "end_time": "2026-10-01T17:15:00Z",
    "teacher_id": 1,
    "status": "completed"
  },
  // ... [truncated]
```
</details>

#### `GET` `/api/lessons/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAllLessons`  
**Сигнатура в бандле:** `{params:{page:s?.page??1,page_size:s?.page_size??12,search:s?.search??"",is_archived:s?.is_archived??!1,status:s?.status,subject_id:s?.subject_id??null,subject_ids:s?.subject_ids??`  

#### `POST` `/api/lessons/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createLessons`  
**Сигнатура в бандле:** `s`  

#### `POST` `/api/lessons/blocks/{a}/runs` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `runTaskCode` · **Timeout:** `38000 ms`  
Запуск кода в песочнице/раннере (`?scope=...`, `timeout: 38000` мс).  
**Сигнатура в бандле:** `y, {params:_?{scope:_}:void 0,timeout:38e3}`  

#### `POST` `/api/lessons/blocks/{e}/theory-contents` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createBlockTheoryContents`  
**Сигнатура в бандле:** `s`  

#### `GET` `/api/lessons/blocks/{s}/hint-slides` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonBlockHintSlides`  

#### `PUT` `/api/lessons/blocks/{s}/hint-slides` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonBlockHintSlidesBulk`  
**Сигнатура в бандле:** `{...e}`  

#### `GET` `/api/lessons/blocks/{s}/questions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonBlockQuestions`  
**Сигнатура в бандле:** `{params:{lesson_id:e}}`  

#### `POST` `/api/lessons/blocks/{s}/questions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createLessonBlockQuestions`  
**Сигнатура в бандле:** `{...e}`  

#### `PUT` `/api/lessons/blocks/{s}/questions/bulk` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonBlockQuestionsBulk`  
**Сигнатура в бандле:** `{...e}`  

#### `DELETE` `/api/lessons/blocks/{s}/questions/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteLessonBlockQuestionsDelete`  

#### `DELETE` `/api/lessons/blocks/{s}/theory-contents/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteBlockTheoryContents`  

#### `PUT` `/api/lessons/blocks/{s}/theory-contents/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateBlockTheoryContents`  
**Сигнатура в бандле:** `t`  

#### `POST` `/api/lessons/blocks/{s}/theory-contents/{e}/runs` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `runTheoryContent`  
**Сигнатура в бандле:** `t`  

#### `POST` `/api/lessons/from-blocks` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createLessonFromBlocks`  
**Сигнатура в бандле:** `s`  

#### `GET` `/api/lessons/{a}/blocks/{_}/attempts/my` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getMyAttempts`  
**Сигнатура в бандле:** `{params:y}`  

#### `POST` `/api/lessons/{e}/blocks` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createSlide`  
**Сигнатура в бандле:** `s`  

#### `POST` `/api/lessons/{e}/blocks/bulk` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createLessonTheoryBlocksBulk`  
**Сигнатура в бандле:** `s`  

#### `PUT` `/api/lessons/{e}/blocks/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateSlide`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/lessons/{e}/blocks/{t}/hint-media` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `uploadTaskHintMedia` · **Content-Type:** `multipart/form-data`  
**Сигнатура в бандле:** `a`  

#### `POST` `/api/lessons/{e}/inline-media` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `uploadInlineMedia` · **Content-Type:** `multipart/form-data`  
**Сигнатура в бандле:** `n`  

#### `DELETE` `/api/lessons/{e}/inline-media/batch` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteInlineMediaBatch`  
**Сигнатура в бандле:** `{data:{items:a}}`  

#### `POST` `/api/lessons/{e}/inline-media/batch` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `uploadInlineMediaBatch` · **Content-Type:** `multipart/form-data`  
**Сигнатура в бандле:** `i`  

#### `GET` `/api/lessons/{e}/manual-tasks/submissions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getManualTaskSubmissions`  
**Сигнатура в бандле:** `{params:t}`  

#### `PATCH` `/api/lessons/{e}/manual-tasks/submissions/{t}/review` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `reviewManualTaskSubmission`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/lessons/{e}/manual-tasks/{t}/attachments/presign` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `presignManualTaskAttachment`  
**Сигнатура в бандле:** `{filename:n.name,content_type:r,content_length:n.size}, {params:a}`  

#### `POST` `/api/lessons/{e}/manual-tasks/{t}/submissions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createManualTaskSubmission`  
**Сигнатура в бандле:** `n, {params:a}`  

#### `GET` `/api/lessons/{e}/notebook-tasks/submissions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonNotebookSubmissions`  
**Сигнатура в бандле:** `{params:t}`  

#### `POST` `/api/lessons/{e}/notebook-tasks/submissions/{t}/executions/retry` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `retryLessonNotebookExecution`  

#### `PATCH` `/api/lessons/{e}/notebook-tasks/submissions/{t}/review` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `reviewLessonNotebookSubmission`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/lessons/{e}/notebook-tasks/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonNotebookWorkspace`  
**Сигнатура в бандле:** `{params:n}`  

#### `POST` `/api/lessons/{e}/notebook-tasks/{t}/attachments/presign` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `presignLessonNotebookAttachment`  
**Сигнатура в бандле:** `{filename:n.name,content_type:r,content_length:n.size}, {params:a}`  

#### `DELETE` `/api/lessons/{e}/notebook-tasks/{t}/grader` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteLessonNotebookGrader`  

#### `GET` `/api/lessons/{e}/notebook-tasks/{t}/grader` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonNotebookGrader`  

#### `PUT` `/api/lessons/{e}/notebook-tasks/{t}/grader` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonNotebookGrader`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/lessons/{e}/notebook-tasks/{t}/grader/presign` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `presignLessonNotebookGrader`  
**Сигнатура в бандле:** `{filename:n.name,content_type:a,content_length:n.size}`  

#### `PATCH` `/api/lessons/{e}/notebook-tasks/{t}/grading` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonNotebookGrading`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/lessons/{e}/notebook-tasks/{t}/preview-runs` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonNotebookPreviewExecutions`  
**Сигнатура в бандле:** `{params:n}`  

#### `POST` `/api/lessons/{e}/notebook-tasks/{t}/preview-runs` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createLessonNotebookPreviewExecution`  
**Сигнатура в бандле:** `void 0, {params:n}`  

#### `PUT` `/api/lessons/{e}/notebook-tasks/{t}/submissions/draft` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `upsertLessonNotebookSubmissionDraft`  
**Сигнатура в бандле:** `n, {params:a}`  

#### `POST` `/api/lessons/{e}/notebook-tasks/{t}/submit` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `submitLessonNotebook`  
**Сигнатура в бандле:** `void 0, {params:n}`  

#### `PUT` `/api/lessons/{e}/notebook-tasks/{t}/template` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonNotebookTemplate`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/lessons/{e}/notebook-tasks/{t}/template/presign` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `presignLessonNotebookTemplate`  
**Сигнатура в бандле:** `{filename:n.name,content_type:a,content_length:n.size}`  

#### `GET` `/api/lessons/{lessonId}/inline-media/{mediaId}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getInlineMediaBlob` · **Response:** `arraybuffer`  
**Сигнатура в бандле:** `{responseType:"arraybuffer"}`  

#### `GET` `/api/lessons/{s}` [Проверено Live: 403]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonItem`  
Детали урока (`?include_hints=true`). Для роли `student` возвращает `403 FORBIDDEN`; ученик использует `/api/lesson-sessions/{id}`.  
**Сигнатура в бандле:** `{params:e}`  
**Query (пример Live):** `include_hints=true`  
<details><summary><b>Live ответ (403) — схема и пример (из lessons_1480.json)</b></summary>

**Структура:**
```json
{
  "error_code": "str",
  "message": "str"
}
```
**Образец (санитизирован):**
```json
{
  "error_code": "FORBIDDEN",
  "message": "Недостаточно прав"
}
```
</details>

#### `PATCH` `/api/lessons/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonById`  
**Сигнатура в бандле:** `k(e)`  

#### `POST` `/api/lessons/{s}/attempts/{e}/submit` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `testSubmit`  
**Сигнатура в бандле:** `t, {params:n}`  

#### `POST` `/api/lessons/{s}/attempts/{e}/test/answer` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `testSubmitAnswer, submitTestAnswer`  
**Сигнатура в бандле:** `t, {params:n}`  

#### `GET` `/api/lessons/{s}/attempts/{e}/test/state` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getTestState`  
**Сигнатура в бандле:** `{params:t}`  

#### `GET` `/api/lessons/{s}/blocks` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonBlocks`  

#### `POST` `/api/lessons/{s}/blocks/from-lesson/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addLessonBlocksFromLesson`  
**Сигнатура в бандле:** `t`  

#### `DELETE` `/api/lessons/{s}/blocks/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteSlide`  

#### `POST` `/api/lessons/{s}/blocks/{e}/hint-slides/view` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `requestTaskHintSlides`  
**Сигнатура в бандле:** `void 0, {params:t}`  

#### `POST` `/api/lessons/{s}/blocks/{e}/test/start` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `testStart`  
**Сигнатура в бандле:** `void 0, {params:t}`  

#### `POST` `/api/lessons/{s}/blocks/{e}/test/start-flow` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `startTest, testSubmitPreview`  
**Сигнатура в бандле:** `void 0, {params:t}`  

#### `POST` `/api/lessons/{s}/blocks/{e}/view` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `markTheoryBlockViewed`  
**Сигнатура в бандле:** `void 0, {params:t}`  

#### `POST` `/api/lessons/{s}/copies` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createLessonCopy`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/lessons/{s}/materials.zip` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `downloadMaterials` · **Response:** `blob` · **Timeout:** `300000 ms`  
**Сигнатура в бандле:** `{responseType:"blob",timeout:3e5,params:e}`  

#### `GET` `/api/lessons/{s}/results` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonResults`  
Таблица результатов группы/ученика по уроку. Query: `lesson_assignment_id`, `session_id`.  
**Сигнатура в бандле:** `{params:e}`  
**Query (пример Live):** `lesson_assignment_id=947&session_id=768`  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_session_768_interactive.json)</b></summary>

**Структура:**
```json
{
  "track_type": "str",
  "group_id": "int",
  "student_id": "NoneType",
  "tasksList": [
    {
      "blockId": "int",
      "problemId": "int",
      "isScored": "bool",
      "taskId": "str",
      "taskName": "str",
      "resolvesCount": "int",
      "attemptedCount": "int"
    }
  ],
  "students": [
    {
      "id": "str",
      "name": "str",
      "solvedTasks": "int",
      "penalty": "int",
      "tasks": [
        "..."
      ]
    }
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "track_type": "group",
  "group_id": 76,
  "student_id": null,
  "tasksList": [
    {
      "blockId": 9024,
      "problemId": 7319,
      "isScored": false,
      "taskId": "A",
      "taskName": "Цветная гирлянда",
      "resolvesCount": 4,
      "attemptedCount": 4
    },
    {
      "blockId": 9025,
      "problemId": 7320,
      "isScored": false,
      "taskId": "B",
      "taskName": "Совместимые ключи",
      "resolvesCount": 4,
      "attemptedCount": 4
    },
    {
      "blockId": 9026,
      "problemId": 7321,
      "isScored": false,
      "taskId": "C",
      "taskName": "Короткое сообщение",
      "resolvesCount": 4,
      "attemptedCount": 4
    },
    {
      "blockId": 9027,
      "problemId": 7322,
      "isScored": false,
      "taskId": "D",
      "taskName": "Движение по полкам",
      "resolvesCount": 4,
      "attemptedCount": 4
  // ... [truncated]
```
</details>

#### `GET` `/api/lessons/{s}/statistics` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonStatistics`  
Сводная статистика решения задач по уроку. Query: `lesson_assignment_id`, `session_id`.  
**Сигнатура в бандле:** `{params:e}`  
**Query (пример Live):** `lesson_assignment_id=947&session_id=768`  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_session_768_interactive.json)</b></summary>

**Структура:**
```json
{
  "lesson_id": "int",
  "track_type": "str",
  "group_id": "int",
  "student_id": "NoneType",
  "solved_tasks": {
    "student_count": "int",
    "total_tasks": "int",
    "average_solved": "float"
  },
  "tasks": [
    {
      "block_id": "int",
      "problem_id": "int",
      "order": "int",
      "title": "str",
      "problem_name": "str",
      "problem_shortname": "str",
      "dj_task_id": "str",
      "attempted_count": "int",
      "solved_count": "int"
    }
  ],
  "languages": {
    "total_solutions": "int",
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "lesson_id": 906,
  "track_type": "group",
  "group_id": 76,
  "student_id": null,
  "solved_tasks": {
    "student_count": 4,
    "total_tasks": 9,
    "average_solved": 7.25
  },
  "tasks": [
    {
      "block_id": 9024,
      "problem_id": 7319,
      "order": 1,
      "title": "Цветная гирлянда",
      "problem_name": "Цветная гирлянда",
      "problem_shortname": "A",
      "dj_task_id": "lvl-4-i-olympiad-practice-lvl4-sem1-03-frequencies-586296-948258",
      "attempted_count": 4,
      "solved_count": 4
    },
    {
      "block_id": 9025,
      "problem_id": 7320,
      "order": 2,
      "title": "Совместимые ключи",
      "problem_name": "Совместимые ключи",
      "problem_shortname": "B",
      "dj_task_id": "lvl-4-i-olympiad-practice-lvl4-sem1-03-frequencies-586297-631340",
      "attempted_count": 4,
      "solved_count": 4
    },
    {
      "block_id": 9026,
      "problem_id": 7321,
      "order": 3,
      "title": "Короткое сообщение",
      "problem_name": "Короткое сообщение",
      "problem_shortname": "C",
  // ... [truncated]
```
</details>

#### `GET` `/api/lessons/{s}/submissions` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonSubmissions`  
Лента посылок по уроку. Query: `page`, `page_size`, `lesson_assignment_id`, `session_id`.  
**Сигнатура в бандле:** `{params:e,paramsSerializer:{indexes:null}}`  
**Query (пример Live):** `page=1&page_size=50&lesson_assignment_id=947&session_id=768`  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_session_768_interactive.json)</b></summary>

**Структура:**
```json
{
  "total": "int",
  "page": "int",
  "page_size": "int",
  "items": [
    {
      "id": "str",
      "submissionNumber": "str",
      "when": "str",
      "time": "str",
      "language": "str",
      "verdict": {
        "code": "..."
      },
      "status": {
        "type": "..."
      },
      "result": "str",
      "contestTime": "str",
      "externalId": "NoneType",
      "score": "NoneType",
      "memory": "NoneType",
      "teamId": "str",
      "teamName": "str",
      "student": {
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "total": 11,
  "page": 1,
  "page_size": 50,
  "items": [
    {
      "id": "38152",
      "submissionNumber": "1",
      "when": "2026-10-01T17:31:55.836600Z",
      "time": "0.451 s",
      "language": "C++",
      "verdict": {
        "code": "correct"
      },
      "status": {
        "type": "accepted"
      },
      "result": "correct",
      "contestTime": "",
      "externalId": null,
      "score": null,
      "memory": null,
      "teamId": "103",
      "teamName": "Пользователь #38152",
      "student": {
        "id": 103,
        "name": "Пользователь #103",
        "teamId": "103"
      },
      "task": {
        "id": 7324,
        "shortName": "F",
        "name": "Полный ряд номеров",
        "slug": "f",
        "link": "/problems/7324/f"
      },
      "difficulty": null,
      "testsPassed": 90,
      "testsTotal": 90,
      "block_id": 9029,
  // ... [truncated]
```
</details>

#### `GET` `/api/lessons/{s}/task-statements.zip` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `downloadTaskStatements` · **Response:** `blob`  
**Сигнатура в бандле:** `{params:e,responseType:"blob"}`  

#### `GET` `/api/lessons/{s}/tasks` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonTasks`  
Список задач урока. Query: `lesson_assignment_id`, `session_id`.  
**Сигнатура в бандле:** `{params:e}`  
**Query (пример Live):** `lesson_assignment_id=947&session_id=768`  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_session_768_interactive.json)</b></summary>

**Структура:**
```json
[
  {
    "taskId": "int",
    "slideNumber": "int",
    "title": "str",
    "hasHomework": "bool",
    "solvedCount": "int",
    "totalCount": "int",
    "difficulty": "NoneType",
    "status": "str"
  }
]
```
**Образец (санитизирован):**
```json
[
  {
    "taskId": 7319,
    "slideNumber": 1,
    "title": "Цветная гирлянда",
    "hasHomework": false,
    "solvedCount": 4,
    "totalCount": 4,
    "difficulty": null,
    "status": "completed"
  },
  {
    "taskId": 7320,
    "slideNumber": 2,
    "title": "Совместимые ключи",
    "hasHomework": false,
    "solvedCount": 4,
    "totalCount": 4,
    "difficulty": null,
    "status": "completed"
  },
  {
    "taskId": 7321,
    "slideNumber": 3,
    "title": "Короткое сообщение",
    "hasHomework": false,
    "solvedCount": 4,
    "totalCount": 4,
    "difficulty": null,
    "status": "completed"
  },
  {
    "taskId": 7322,
    "slideNumber": 4,
    "title": "Движение по полкам",
    "hasHomework": false,
    "solvedCount": 4,
    "totalCount": 4,
    "difficulty": null,
    "status": "completed"
  // ... [truncated]
```
</details>

#### `GET` `/api/lessons/{s}/tasks/{e}/submissions` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonSubmissionsForProblemAllGroup`  
Посылки по конкретной задаче. Query: `lesson_assignment_id`, `session_id`, `page`, `page_size`, `test_submit`, `only_my`.  
**Сигнатура в бандле:** `{params:t}`  
**Query (пример Live):** `lesson_assignment_id=1267&session_id=899&page=1&page_size=10&test_submit=false&only_my=true`  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_sessions_899.json)</b></summary>

**Структура:**
```json
{
  "total": "int",
  "page": "int",
  "page_size": "int",
  "items": [
    {
      "id": "str",
      "submissionNumber": "str",
      "when": "str",
      "time": "str",
      "language": "str",
      "verdict": {
        "code": "..."
      },
      "status": {
        "type": "..."
      },
      "result": "str",
      "contestTime": "str",
      "externalId": "NoneType",
      "score": "NoneType",
      "memory": "NoneType",
      "teamId": "str",
      "teamName": "str",
      "student": {
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "total": 1,
  "page": 1,
  "page_size": 10,
  "items": [
    {
      "id": "42868",
      "submissionNumber": "1",
      "when": "2026-10-08T16:00:00.390600Z",
      "time": "0.018 s",
      "language": "C++",
      "verdict": {
        "code": "correct"
      },
      "status": {
        "type": "accepted"
      },
      "result": "correct",
      "contestTime": "",
      "externalId": null,
      "score": null,
      "memory": null,
      "teamId": "103",
      "teamName": "Пользователь #42868",
      "student": {
        "id": 103,
        "name": "Пользователь #103",
        "teamId": "103"
      },
      "task": {
        "id": 7482,
        "shortName": "A",
        "name": "Перестановки ящиков",
        "slug": "a",
        "link": "/problems/7482/a"
      },
      "difficulty": null,
      "testsPassed": 92,
      "testsTotal": 92
    }
  // ... [truncated]
```
</details>

### 2.5 Задачи и редактор задач (`problems`, `problem-editor`) (24)

#### `GET` `/api/problem-editor/jobs/{encodeURIComponent(t)}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getJob`  

#### `POST` `/api/problem-editor/jobs/{encodeURIComponent(t)}/cancel` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `cancelJob`  

#### `GET` `/api/problem-editor/problems` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `catalog`  
**Сигнатура в бандле:** `{params:t}`  

#### `POST` `/api/problem-editor/problems` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `create`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/problem-editor/problems/open` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `openFromLesson`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/problem-editor/problems/{n.problemId}/versions/{n.contentRevision}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getVersion, getJob`  

#### `GET` `/api/problem-editor/problems/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `get`  

#### `PUT` `/api/problem-editor/problems/{t}/draft` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `save`  
**Сигнатура в бандле:** `g`  

#### `POST` `/api/problem-editor/problems/{t}/import-execution` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `importExecution`  
**Сигнатура в бандле:** `{draftRevision:n}`  

#### `GET` `/api/problem-editor/problems/{t}/jobs` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `jobs`  

#### `POST` `/api/problem-editor/problems/{t}/jobs` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `startJob`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/problem-editor/publications/{e}/attachments/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `downloadPublishedAttachment` · **Response:** `blob`  
**Сигнатура в бандле:** `{responseType:"blob"}`  

#### `POST` `/api/problem-editor/sources/{e.sourceProblemId}/draft` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `save`  
**Сигнатура в бандле:** `c`  

#### `GET` `/api/problem-editor/sources/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `get`  

#### `GET` `/api/problems` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `catalog, getAllProblems`  
Каталог задач (`page`, `page_size`, `search`, `load_related`).  
**Сигнатура в бандле:** `{params:r}`  

#### `DELETE` `/api/problems/examples/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteProblemExamplesById`  

#### `PUT` `/api/problems/examples/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateProblemExamplesId`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/problems/{e}` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getProblemById, getTaskItem`  
Условие задачи, примеры, ограничения, статистика. Query: `lesson_id`, `scope`.  
**Query (пример Live):** `lesson_id=906&scope=group:76`  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_session_768_interactive.json)</b></summary>

**Структура:**
```json
{
  "id": "int",
  "taskHeaderData": {
    "title": "str",
    "shortTitle": "str",
    "djTaskId": "str",
    "contestId": "int",
    "statement": "str",
    "input_format": "str",
    "output_format": "str",
    "difficulty": "NoneType",
    "tags": "NoneType",
    "isHomework": "bool",
    "testTime": "NoneType",
    "statistics": {
      "solvedCount": "int",
      "totalCount": "int",
      "lastSent": "str"
    }
  },
  "examples": [
    {
      "id": "int",
      "inputData": "str",
      "outputData": "str",
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "id": 7319,
  "taskHeaderData": {
    "title": "Цветная гирлянда",
    "shortTitle": "A",
    "djTaskId": "lvl-4-i-olympiad-practice-lvl4-sem1-03-frequencies-586296-948258",
    "contestId": 672,
    "statement": "Гермиона делает гирлянду из ровно $m$ цветных деталей. Имеются $n$ квадратных листов площади $1$; цвет каждого задан буквой.\n\nЛист можно разрезать на сколько угодно деталей положительной площади, но склеивать куски в одну деталь нельзя. Требуемые цвета $m$ деталей известны; порядок деталей свободен. Какую наибольшую общую площадь может иметь гирлянда? Лишние листы и обрезки разрешено не использовать.",
    "input_format": "Две непустые строки из маленьких английских букв. Первая задаёт цвета листов, вторая – цвета требуемых деталей. Длины обеих строк от $1$ до $1000$.",
    "output_format": "Максимальную общую площадь; если гирлянду сделать невозможно – $-1$. Ответ всегда целый.",
    "difficulty": null,
    "tags": null,
    "isHomework": false,
    "testTime": null,
    "statistics": {
      "solvedCount": 4,
      "totalCount": 5,
      "lastSent": "Пользователь"
    }
  },
  "examples": [
    {
      "id": 33289,
      "inputData": "aaabbac\r\naabbccac\r",
      "outputData": "6\r",
      "description": null
    },
    {
      "id": 33290,
      "inputData": "a\r\nz\r",
      "outputData": "-1\r",
      "description": null
    }
  ],
  "note": {
    "title": "Note",
    "text": "В первом примере используются три листа $a$, два $b$ и один $c$; лист $c$ можно разделить на три детали. Цвета $z$ во втором примере нет."
  },
  "files": []
}
```
</details>

#### `GET` `/api/problems/{e}/statement.pdf` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `downloadStatementPdf` · **Response:** `blob`  
PDF условия задачи (`responseType: blob`).  
**Сигнатура в бандле:** `{responseType:"blob"}`  

#### `GET` `/api/problems/{problemId}/statement-media/{mediaId}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **Response:** `arraybuffer`  
**Сигнатура в бандле:** `{responseType:"arraybuffer"}`  

#### `POST` `/api/problems/{t}/examples` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addProblemExamplesId`  
**Сигнатура в бандле:** `e`  

#### `PUT` `/api/problems/{t}/extra` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateContestExtra`  
**Сигнатура в бандле:** `e`  

#### `DELETE` `/api/problems/{t}/statement-media/batch` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteStatementMediaBatch`  
**Сигнатура в бандле:** `{data:{items:a}}`  

#### `POST` `/api/problems/{t}/statement-media/batch` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `uploadStatementMediaBatch` · **Content-Type:** `multipart/form-data`  
**Сигнатура в бандле:** `p`  

### 2.6 Контесты и тестирование (`contests`, `programming-languages`) (6)

#### `GET` `/api/contests/submissions/queue` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getSubmissionQueue`  
Очередь тестирования посылок.  
**Сигнатура в бандле:** `{params:e,signal:s}`  

#### `GET` `/api/contests/{contestId}/submissions/stream` [Статический контракт]
**Сервис:** `Main` (`fetch-sse`) · **JS:** `Pi (submission status SSE)` · **Response:** `text/event-stream`  
SSE-стрим статуса проверки посылки (`?submission_id=...`, событие `submission_status_updated`).  
**Сигнатура в бандле:** `?submission_id={submissionId}, {credentials:"include",signal}`  

#### `GET` `/api/contests/{e}/submissions/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getSubmission`  
**Сигнатура в бандле:** `{signal:i}`  

#### `GET` `/api/contests/{e}/submissions/{s}/details` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getSubmissionDetails`  

#### `POST` `/api/contests/{e}/submit` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `submitContest` · **Content-Type:** `multipart/form-data`  
Отправка решения задачи контеста (`multipart/form-data`: `problem_shortname`, `langid`, `solution`, `test_submit`, `lesson_id`, `lesson_assignment_id`, `group_id`/`student_id`, query `?scope=...`).  
**Сигнатура в бандле:** `n, {params:a?.scope?{scope:a.scope}:void 0}`  

#### `GET` `/api/programming-languages/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLanguages`  
**Сигнатура в бандле:** `{params:{active_only:t}}`  

### 2.7 Домашние задания (`homeworks`) (5)

#### `GET` `/api/homeworks/` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getHomeWorks`  
Список ДЗ (`status=pending|debt|completed`, `page`, `page_size`).  
**Сигнатура в бандле:** `{params:s}`  
**Query (пример Live):** `status=debt&page=1&page_size=12`  
<details><summary><b>Live ответ (200) — схема и пример (из homeworks_interactive.json)</b></summary>

**Структура:**
```json
{
  "total": "int",
  "page": "int",
  "pageSize": "int",
  "items": [
    {
      "id": "int",
      "lessonBlockId": "int",
      "sessionId": "int",
      "lessonId": "int",
      "groupId": "int",
      "studentId": "int",
      "trackId": "str",
      "trackType": "str",
      "title": "str",
      "lessonTitle": "str",
      "type": "str",
      "issueMode": "str",
      "issuedAt": "str",
      "deadline": "str",
      "startTime": "str",
      "status": "str",
      "isHomework": "bool",
      "problemId": "int",
      "djTaskId": "str",
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "total": 6,
  "page": 1,
  "pageSize": 12,
  "items": [
    {
      "id": 130823,
      "lessonBlockId": 9067,
      "sessionId": 507,
      "lessonId": 910,
      "groupId": 76,
      "studentId": 103,
      "trackId": "group:76",
      "trackType": "group",
      "title": "Четыре надписи",
      "lessonTitle": "ОлПрактика lvl 4. Семестр I — 1. Моделирование",
      "type": "task",
      "issueMode": "auto_lesson_date",
      "issuedAt": "2026-09-17T15:45:00Z",
      "deadline": "2026-09-20T15:45:00Z",
      "startTime": "2026-09-17T15:45:00Z",
      "status": "debt",
      "isHomework": true,
      "problemId": 7362,
      "djTaskId": "lvl-4-i-olympiad-practice-lvl4-sem1-01-simulation-586230-83baf5",
      "contestId": 676,
      "shortname": "H",
      "name": "Четыре надписи",
      "statement": "Джарвис выбирает одну из четырёх надписей $A, B, C, D$. Надпись выделяется, если она хотя бы вдвое короче каждой из остальных трёх надписей или хотя бы вдвое длиннее каждой из них.\n\nЕсли выделяется ровно одна надпись, Джарвис выбирает её. Во всех остальных случаях он выбирает $C$. Какую букву он выберет?",
      "maxScore": null,
      "maxAttempts": null
    },
    {
      "id": 130824,
      "lessonBlockId": 9068,
      "sessionId": 507,
      "lessonId": 910,
      "groupId": 76,
      "studentId": 103,
      "trackId": "group:76",
  // ... [truncated]
```
</details>

#### `GET` `/api/homeworks/statistics` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getAllHomeWorksStatistics`  
Статистика выполнения ДЗ.  
**Сигнатура в бандле:** `{params:s}`  
<details><summary><b>Live ответ (200) — схема и пример (из homeworks.json)</b></summary>

**Структура:**
```json
{
  "averageCompletedTasks": "float",
  "completionPercentage": "float",
  "averageAttempts": "float",
  "unsolvedTasks": "int",
  "debtTasks": "int",
  "averageCompletedTasksImprovement": "float",
  "completionPercentageImprovement": "float",
  "averageAttemptsImprovement": "float",
  "unsolvedTasksImprovement": "float",
  "debtTasksImprovement": "float"
}
```
**Образец (санитизирован):**
```json
{
  "averageCompletedTasks": 0.0,
  "completionPercentage": 0.0,
  "averageAttempts": 0.0,
  "unsolvedTasks": 0,
  "debtTasks": 0,
  "averageCompletedTasksImprovement": 0.0,
  "completionPercentageImprovement": 0.0,
  "averageAttemptsImprovement": 0.0,
  "unsolvedTasksImprovement": -100.0,
  "debtTasksImprovement": -100.0
}
```
</details>

#### `GET` `/api/homeworks/{s}/manual-submissions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getManualHomeWorkSubmissions`  
**Сигнатура в бандле:** `{params:e,signal:a}`  

#### `GET` `/api/homeworks/{s}/submissions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getHomeWorkSubmissions`  
**Сигнатура в бандле:** `{params:e}`  

#### `POST` `/api/homeworks/{s}/submit` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `submitHomeWork` · **Content-Type:** `multipart/form-data`  
Отправка ДЗ (`multipart/form-data`: `langid`, `solution`[], `test_submit`).  
**Сигнатура в бандле:** `o`  

### 2.8 Цели и олимпиады (`goals`) (6)

#### `GET` `/api/goals` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getAllGoals`  
Список целей (`month`, `year`, `source=student|parent|staff`).  
**Сигнатура в бандле:** `{params:s}`  
**Query (пример Live):** `month=11&year=2026&source=student`  
<details><summary><b>Live ответ (200) — схема и пример (из goals.json)</b></summary>

**Структура:**
```json
{
  "period_start": "str",
  "period_end": "str",
  "month": "int",
  "year": "int",
  "pagination": {
    "has_prev": "bool",
    "has_next": "bool"
  },
  "items": []
}
```
**Образец (санитизирован):**
```json
{
  "period_start": "2026-11-01T00:00:00Z",
  "period_end": "2026-12-01T00:00:00Z",
  "month": 11,
  "year": 2026,
  "pagination": {
    "has_prev": false,
    "has_next": false
  },
  "items": []
}
```
</details>

#### `POST` `/api/goals/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createGoal`  
Создание цели.  
**Сигнатура в бандле:** `s, {params:r}`  

#### `GET` `/api/goals/olympiads` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getOlympiads`  
Олимпиадные цели (`month`, `year`).  
**Сигнатура в бандле:** `{params:{month:s,year:r}}`  
<details><summary><b>Live ответ (200) — схема и пример (из goals.json)</b></summary>

**Структура:**
```json
{
  "month": "int",
  "year": "int",
  "pagination": {
    "has_prev": "bool",
    "has_next": "bool"
  },
  "items": []
}
```
**Образец (санитизирован):**
```json
{
  "month": 11,
  "year": 2026,
  "pagination": {
    "has_prev": false,
    "has_next": false
  },
  "items": []
}
```
</details>

#### `GET` `/api/goals/olympiads/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getOlympiadItem`  

#### `DELETE` `/api/goals/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteGoal`  
Удаление цели по ID.  

#### `PUT` `/api/goals/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateGoal`  
Обновление цели по ID.  
**Сигнатура в бандле:** `r`  

### 2.9 Курсы и самообучение (`courses`, `course-enrollments`, `course-avatar-templates`) (24)

#### `GET` `/api/course-avatar-templates` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getTemplatesCourses`  
**Сигнатура в бандле:** `{ params: e }`  

#### `GET` `/api/course-enrollments/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAll`  
**Сигнатура в бандле:** `{ params: di(e, { removeEmptyString: !0 }) }`  

#### `POST` `/api/course-enrollments/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `create`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/course-enrollments/access-codes/redeem` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `redeemAccessCode`  
Активация кода доступа к курсу.  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/course-enrollments/invitations/unassigned` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getUnassigned`  
**Сигнатура в бандле:** `{ params: di(e, { removeEmptyString: !0 }) }`  

#### `POST` `/api/course-enrollments/invitations/unassigned` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `saveUnassigned`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/course-enrollments/invitations/unassigned/{e.inviteId}/code` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `shareInvite`  

#### `GET` `/api/course-enrollments/my` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getMy`  
Мои записи на курсы самообучения.  
<details><summary><b>Live ответ (200) — схема и пример (из courses.json)</b></summary>

**Структура:**
```json
[]
```
**Образец (санитизирован):**
```json
[]
```
</details>

#### `GET` `/api/course-enrollments/students` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getStudents`  
**Сигнатура в бандле:** `{ params: di(e, { removeEmptyString: !0 }) }`  

#### `POST` `/api/course-enrollments/{e.enrollmentId}/invitation` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `shareInvite`  

#### `GET` `/api/course-enrollments/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getById`  

#### `PATCH` `/api/course-enrollments/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `update`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/course-enrollments/{e}/lessons/{t}/content` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonContent`  

#### `PATCH` `/api/course-enrollments/{e}/lessons/{t}/progress` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonProgress`  
**Сигнатура в бандле:** `{ current_block_id: n }`  

#### `GET` `/api/courses/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAllCourses`  
Каталог курсов (`page`, `page_size`, `is_archived`, `status`, `search`, `subject_id`, `subject_ids`).  
**Сигнатура в бандле:** `{ params: { page: e?.page ?? 1, page_size: e?.page_size ?? 12, is_archived: e?.is_archived ?? !1, status: e?.status ?? null, search: e?.search ?? null, s`  

#### `POST` `/api/courses/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createCourse`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/courses/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getCourseById, getCurrentCourse`  

#### `POST` `/api/courses/{e}/forks` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `forkCourse`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/courses/{e}/lessons` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getCourseLessons`  

#### `DELETE` `/api/courses/{e}/lessons/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteLessonByCourse`  

#### `GET` `/api/courses/{e}/materials.zip` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `downloadMaterials` · **Response:** `blob` · **Timeout:** `300000 ms`  
**Сигнатура в бандле:** `{ responseType: "blob", timeout: 3e5, params: t }`  

#### `PATCH` `/api/courses/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateCourse`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/courses/{t}/lessons` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createLessonByCourse`  
**Сигнатура в бандле:** `{ lesson_ids: n }`  

#### `PUT` `/api/courses/{t}/lessons/{n}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonByCourse`  
**Сигнатура в бандле:** `{ course_order: r }`  

### 2.10 Треки обучения (`learning-tracks`) (12)

#### `GET` `/api/learning-tracks/{s}/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getDetail`  
**Сигнатура в бандле:** `{params:{student_id:t}}`  

#### `GET` `/api/learning-tracks/{s}/{a}/activity` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getActivity`  
**Сигнатура в бандле:** `{params:{student_id:t,period:e,page:r,limit:c}}`  

#### `GET` `/api/learning-tracks/{s}/{a}/sessions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getSessions`  
**Сигнатура в бандле:** `{params:{student_id:t,list_status:e,page:r,page_size:c}}`  

#### `PATCH` `/api/learning-tracks/{s}/{a}/stage-steps/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateStageStep`  
**Сигнатура в бандле:** `{is_completed:e}`  

#### `GET` `/api/learning-tracks/{s}/{a}/stages` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getStages`  
**Сигнатура в бандле:** `{params:{archived:t,student_id:e}}`  

#### `POST` `/api/learning-tracks/{s}/{a}/stages` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createStage`  
**Сигнатура в бандле:** `t`  

#### `PATCH` `/api/learning-tracks/{s}/{a}/stages/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateStage`  
**Сигнатура в бандле:** `e`  

#### `PATCH` `/api/learning-tracks/{s}/{a}/stages/{t}/archive` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `archiveStage`  
**Сигнатура в бандле:** `{is_archived:e}`  

#### `PUT` `/api/learning-tracks/{s}/{a}/stages/{t}/steps` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `syncStageSteps`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/learning-tracks/{s}/{a}/statistics` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getStatistics`  
**Сигнатура в бандле:** `{params:{student_id:t,period:e}}`  

#### `GET` `/api/learning-tracks/{s}/{a}/statistics/{t}/details` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getStatisticDetails`  
**Сигнатура в бандле:** `{params:{student_id:e,period:r,page:c,page_size:i}}`  

#### `GET` `/api/learning-tracks/{s}/{a}/task-statistics` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getTaskStatistics`  
**Сигнатура в бандле:** `{params:{student_id:t,period:e}}`  

### 2.11 Расписание и календарь (`schedule`, `calendar`) (30)

#### `GET` `/api/calendar/conference-rooms` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getConferenceRooms`  
**Сигнатура в бандле:** `{params:{search:e}}`  

#### `POST` `/api/calendar/conference-rooms` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createConferenceRoom`  
**Сигнатура в бандле:** `e`  

#### `PATCH` `/api/calendar/conference-rooms/{e.roomId}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateConferenceRoom`  
**Сигнатура в бандле:** `e.data`  

#### `POST` `/api/calendar/conflicts/preview` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `previewConflicts`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/calendar/events` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getEvents`  
**Сигнатура в бандле:** `{params:e,paramsSerializer:{indexes:null}}`  

#### `POST` `/api/calendar/events` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createEvent`  
**Сигнатура в бандле:** `e`  

#### `PATCH` `/api/calendar/events/{e.eventId}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateEvent`  
**Сигнатура в бандле:** `e.data, {params:{scope:e.scope}}`  

#### `POST` `/api/calendar/events/{e.eventId}/{e.action}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `runEventAction`  
**Сигнатура в бандле:** `{scope:e.scope,reason:e.reason}`  

#### `GET` `/api/calendar/events/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getEvent`  

#### `GET` `/api/calendar/events/{e}/changes` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getChanges`  

#### `GET` `/api/calendar/layers` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLayers`  
**Сигнатура в бандле:** `{params:e,paramsSerializer:{indexes:null}}`  

#### `GET` `/api/calendar/rates/{e.ownerType}/{e.ownerId}/{e.teacherId}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getTrackRates`  

#### `GET` `/api/schedule/plan` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getSchedulePlan`  
**Сигнатура в бандле:** `{params:e}`  

#### `POST` `/api/schedule/plan/courses` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addSchedulePlanCourses`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `DELETE` `/api/schedule/plan/courses/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `removeSchedulePlanCourse`  
**Сигнатура в бандле:** `{params:n}`  

#### `POST` `/api/schedule/plan/lessons` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addSchedulePlanLessons`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `PUT` `/api/schedule/plan/lessons/order` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateSchedulePlanLessonOrder`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `DELETE` `/api/schedule/plan/lessons/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `removeSchedulePlanLesson`  
**Сигнатура в бандле:** `{params:n}`  

#### `POST` `/api/schedule/recurrence/change` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `changeScheduleRecurrence`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `PATCH` `/api/schedule/sessions/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateStandaloneSession`  
**Сигнатура в бандле:** `n, {params:e}`  

#### `GET` `/api/schedule/slots` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getScheduleSlots`  
**Сигнатура в бандле:** `{params:e}`  

#### `POST` `/api/schedule/slots/assignments/clear` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `clearScheduleSlotAssignments`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `POST` `/api/schedule/slots/fill` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `fillScheduleSlots`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `POST` `/api/schedule/slots/generate` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `generateScheduleSlots`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `POST` `/api/schedule/slots/save` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `saveScheduleSlots`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `PATCH` `/api/schedule/slots/{e.slotId}/early-access` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateScheduleSlotEarlyAccess`  
**Сигнатура в бандле:** `e.params, {params:e.owner}`  

#### `PATCH` `/api/schedule/slots/{n}/teacher` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateScheduleSlotTeacher`  
**Сигнатура в бандле:** `{teacher_id:t}, {params:s}`  

#### `PUT` `/api/schedule/slots/{s.id}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateScheduleSlotTime`  
**Сигнатура в бандле:** `n, {params:e}`  

#### `DELETE` `/api/schedule/slots/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteScheduleSlot`  
**Сигнатура в бандле:** `{params:e}`  

#### `PATCH` `/api/schedule/slots/{s}/reschedule` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `rescheduleSlotWithTeacher`  
**Сигнатура в бандле:** `{...n,teacher_id:t}, {params:e}`  

### 2.12 Журналы и посещаемость (`gradebooks`) (14)

#### `GET` `/api/gradebooks/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getGradebooks`  
**Сигнатура в бандле:** `{params:o(s)}`  

#### `PATCH` `/api/gradebooks/entries/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateGradebookEntry`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/gradebooks/groups/{s}/summary` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getGroupSummary`  
**Сигнатура в бандле:** `{params:o(e)}`  

#### `POST` `/api/gradebooks/individual/sessions/{s}/attendance` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `markIndividualAttendance`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/gradebooks/individual/sessions/{s}/sheet` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualSheet`  

#### `PATCH` `/api/gradebooks/individual/sessions/{s}/sheet` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateIndividualSheet`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/gradebooks/individual/sessions/{s}/submit` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `submitIndividualSheet`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/gradebooks/individual/tracks/{s}/history` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualTrackHistory`  
**Сигнатура в бандле:** `{params:o(e)}`  

#### `POST` `/api/gradebooks/sessions/{s}/attendance/confirm` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `confirmAttendanceSuggestions`  
**Сигнатура в бандле:** `e`  

#### `PATCH` `/api/gradebooks/sessions/{s}/rows/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateLessonSheetRow`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/gradebooks/sessions/{s}/sheet` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonSheet`  

#### `GET` `/api/gradebooks/statistics` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getGradebookStatistics`  
**Сигнатура в бандле:** `{params:o(s)}`  

#### `GET` `/api/gradebooks/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getGradebook`  
**Сигнатура в бандле:** `{params:e}`  

#### `PATCH` `/api/gradebooks/{s}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateGradebook`  
**Сигнатура в бандле:** `e`  

### 2.13 Группы, индивидуальные треки и лагеря (`groups`, `individual`, `camps`) (64)

#### `GET` `/api/camps/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAllCamps`  
**Сигнатура в бандле:** `{params:{page:e?.page??1,page_size:e?.page_size??12,search:e?.search??"",is_archived:e?.is_archived??!1,student_id:e?.student_id,status:e?.status}}`  

#### `POST` `/api/camps/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createCamp`  
**Сигнатура в бандле:** `e`  

#### `DELETE` `/api/camps/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteCampById`  

#### `GET` `/api/camps/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getCampById`  

#### `PATCH` `/api/camps/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateCamp`  
**Сигнатура в бандле:** `s`  

#### `POST` `/api/camps/{e}/groups/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createCampByGroups`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/camps/{e}/intensive/reports` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIntensiveCampReports`  
**Сигнатура в бандле:** `{params:s}`  

#### `GET` `/api/camps/{t}/groups/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getGroupByCampById`  
**Сигнатура в бандле:** `{ params: n }`  

#### `DELETE` `/api/camps/{t}/groups/{n}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteCampGroupById`  
**Сигнатура в бандле:** `{ params: { archive: r } }`  

#### `PATCH` `/api/camps/{t}/groups/{n}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateCampGroupById`  
**Сигнатура в бандле:** `r`  

#### `DELETE` `/api/camps/{t}/groups/{n}/participants/{r}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `removeCampParticipantByGroup`  

#### `POST` `/api/camps/{t}/groups/{n}/participants/{r}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addCampParticipantByGroup`  

#### `GET` `/api/groups/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAllGroups`  
**Сигнатура в бандле:** `{ params: di(e, { removeEmptyString: !0 }), paramsSerializer: { indexes: null } }`  

#### `POST` `/api/groups/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createGroup`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/groups/schedule/slots` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAllScheduleSlotsByGroup`  
**Сигнатура в бандле:** `{ params: l }`  

#### `GET` `/api/groups/sessions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getSessions`  
**Сигнатура в бандле:** `{ params: e }`  

#### `DELETE` `/api/groups/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `archiveGroup`  
**Сигнатура в бандле:** `{ params: { archive: !0 } }`  

#### `GET` `/api/groups/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getGroupsById`  

#### `PATCH` `/api/groups/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateGroup`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/groups/{e}/conference` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getGroupConference`  

#### `PATCH` `/api/groups/{e}/conference` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateGroupConference`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/groups/{e}/courses` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getCoursesByGroupId`  

#### `DELETE` `/api/groups/{e}/courses/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `removeCourseByGroup`  

#### `POST` `/api/groups/{e}/courses?generate_course_schedule_for_full_period={n??!1}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addCourseByGroup`  
**Сигнатура в бандле:** `{ ids: t }`  

#### `GET` `/api/groups/{e}/info` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getInfoByGroup`  
**Сигнатура в бандле:** `{ params: t, paramsSerializer: { indexes: null } }`  

#### `GET` `/api/groups/{e}/lessons` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getLessonsByGroupId`  

#### `POST` `/api/groups/{e}/lessons` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addLessonByGroup`  
**Сигнатура в бандле:** `{ ids: t }`  

#### `DELETE` `/api/groups/{e}/lessons/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `removeLessonByGroup`  

#### `GET` `/api/groups/{e}/plan` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getPlanByGroup`  

#### `POST` `/api/groups/{e}/schedule/slots/generate` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `generateScheduleByGroupId`  
**Сигнатура в бандле:** `t`  

#### `PATCH` `/api/groups/{e}/teacher` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `changeGroupTeacher`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/groups/{e}/users` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getUsersByGroupsId`  

#### `POST` `/api/groups/{e}/users` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addUsersByGroup`  
**Сигнатура в бандле:** `{ ids: t }`  

#### `DELETE` `/api/groups/{e}/users/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `removeUsersByGroup`  

#### `GET` `/api/groups/{t}/schedule/slots` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getScheduleByGroupId, getScheduleSlotsByGroupId`  
**Сигнатура в бандле:** `{ params: n }`  

#### `POST` `/api/groups/{t}/schedule/slots` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createScheduleByGroupId`  
**Сигнатура в бандле:** `{ ...n }`  

#### `POST` `/api/groups/{t}/schedule/slots/fill` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `fillScheduleSlotsByGroupId`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/groups/{t}/schedule/slots/save` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `saveScheduleSlotsByGroupId`  
**Сигнатура в бандле:** `n`  

#### `PUT` `/api/groups/{t}/schedule/slots/{n}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateScheduleByGroupIdAndScheduleId`  
**Сигнатура в бандле:** `{ ...r }`  

#### `PATCH` `/api/groups/{t}/schedule/slots/{n}/status` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateScheduleStatusBySlotId`  
**Сигнатура в бандле:** `{ ...r }`  

#### `PATCH` `/api/groups/{t}/schedule/slots/{n}/teacher` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateScheduleTeacherBySlotId`  
**Сигнатура в бандле:** `{ ...r }`  

#### `GET` `/api/individual/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualTracks`  
**Сигнатура в бандле:** `{ params: di(e, { removeEmptyString: !0 }), paramsSerializer: { indexes: null } }`  

#### `POST` `/api/individual/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createIndividualTrack`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/individual/schedule/slots` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualSessionsSlots`  
**Сигнатура в бандле:** `{ params: e }`  

#### `POST` `/api/individual/sessions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createIndividualSessions`  
**Сигнатура в бандле:** `e`  

#### `DELETE` `/api/individual/sessions/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteIndividualSessionsById`  

#### `PUT` `/api/individual/sessions/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateIndividualSessionsById`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/individual/templates` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualTemplates`  
**Сигнатура в бандле:** `{ params: e }`  

#### `POST` `/api/individual/templates` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createIndividualTemplate`  
**Сигнатура в бандле:** `e`  

#### `DELETE` `/api/individual/templates/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteIndividualTemplate`  

#### `GET` `/api/individual/templates/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualTemplate`  

#### `PATCH` `/api/individual/templates/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateIndividualTemplate`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/individual/templates/{t}/generate` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `generateIndividualTemplateSessions`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/individual/{e}/schedule/slots/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualScheduleSlotsByIndividualTrackIdAndSlotId`  

#### `GET` `/api/individual/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualTrackHeader`  
**Сигнатура в бандле:** `{ params: n }`  

#### `PATCH` `/api/individual/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateIndividualTrack`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/individual/{t}/schedule/slots` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getIndividualScheduleSlotsByIndividualTrackId`  
**Сигнатура в бандле:** `{ params: n }`  

#### `POST` `/api/individual/{t}/schedule/slots` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createIndividualScheduleSlot`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/individual/{t}/schedule/slots/generate` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `generateIndividualScheduleSlots`  
**Сигнатура в бандле:** `n`  

#### `DELETE` `/api/individual/{t}/schedule/slots/{n}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteIndividualScheduleSlot`  

#### `PUT` `/api/individual/{t}/schedule/slots/{n}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateIndividualScheduleSlot`  
**Сигнатура в бандле:** `r`  

#### `POST` `/api/individual/{t}/schedule/slots/{n}/generate` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `generateIndividualScheduleSlotSessions`  

#### `PATCH` `/api/individual/{t}/schedule/slots/{n}/status` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateIndividualScheduleSlotStatus`  
**Сигнатура в бандле:** `r`  

#### `PATCH` `/api/individual/{t}/schedule/slots/{n}/teacher` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateIndividualScheduleSlotTeacher`  
**Сигнатура в бандле:** `r`  

### 2.14 Финансы и биллинг (`finance`, `payments`, `lesson-credits`) (32)

#### `POST` `/api/finance/billing-periods` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createBillingPeriod`  
**Сигнатура в бандле:** `a`  

#### `GET` `/api/finance/billing-periods/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getBillingPeriod`  

#### `PATCH` `/api/finance/billing-periods/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateBillingPeriod`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/finance/bonuses` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addBonus`  
**Сигнатура в бандле:** `a`  

#### `PATCH` `/api/finance/bonuses/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateBonus`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/finance/charges` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `addCharge`  
**Сигнатура в бандле:** `a`  

#### `PATCH` `/api/finance/charges/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateCharge`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/finance/groups/{a}/summary` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getGroupSummary`  
**Сигнатура в бандле:** `{params:e}`  

#### `GET` `/api/finance/history` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getFinanceHistory`  
**Сигнатура в бандле:** `{params:a}`  

#### `POST` `/api/finance/invoices` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createInvoice`  
**Сигнатура в бандле:** `a`  

#### `PATCH` `/api/finance/invoices/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateInvoice`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/finance/me/summary` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getFinanceSummary`  
**Сигнатура в бандле:** `{params:a}`  

#### `PATCH` `/api/finance/payroll/adjustments/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `patchPayrollAdjustment`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/finance/payroll/me/periods` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `listMyPayrollPeriods`  
**Сигнатура в бандле:** `{params:a}`  

#### `GET` `/api/finance/payroll/me/periods/{a}/lessons` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `listMyPayrollPeriodLessons`  
**Сигнатура в бандле:** `{params:e}`  

#### `GET` `/api/finance/payroll/me/statistics` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getMyPayrollYearStatistics`  
**Сигнатура в бандле:** `{params:a}`  

#### `PATCH` `/api/finance/payroll/periods/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `patchPayrollPeriod`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/finance/payroll/periods/{a}/adjustments` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createPayrollAdjustment`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/finance/payroll/teachers/{a}/periods` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `listTeacherPayrollPeriods`  
**Сигнатура в бандле:** `{params:e}`  

#### `GET` `/api/finance/payroll/teachers/{a}/periods/{e}/lessons` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `listTeacherPayrollPeriodLessons`  
**Сигнатура в бандле:** `{params:t}`  

#### `GET` `/api/finance/users/{a}/summary` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getUserSummary`  
**Сигнатура в бандле:** `{params:e}`  

#### `GET` `/api/finance/wallets/users/{a}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getUserWallet`  

#### `GET` `/api/lesson-credits/me/balance-overview` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getParentBalanceOverview`  
**Сигнатура в бандле:** `{params:t}`  

#### `GET` `/api/payments/bills/{e}` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `getPaymentBill`  

#### `GET` `/api/payments/my/bills/{e}` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `getMyPaymentBill`  

#### `GET` `/api/payments/my/table` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `getMyPaymentsTable`  
**Сигнатура в бандле:** `{params:e}`  

#### `POST` `/api/payments/my/wallet/top-up` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `createMyWalletTopUpCheckout`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/payments/my/{e}/checkout` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `createMyPaymentCheckout` · **Headers:** `Idempotency-Key`  
Инициация оплаты счёта (передаётся заголовок `Idempotency-Key`).  
**Сигнатура в бандле:** `t, {headers:{"Idempotency-Key":a}}`  

#### `POST` `/api/payments/platform/bills` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `createPaymentBill`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/payments/platform/scopes/{e.scopeType}/{e.scopeId}/preview` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `getPaymentScopePreview`  
**Сигнатура в бандле:** `{params:{student_id:e.studentId}}`  

#### `GET` `/api/payments/table` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `getPaymentsTable`  
**Сигнатура в бандле:** `{params:e}`  

#### `GET` `/api/payments/turnover` [Статический контракт]
**Сервис:** `Billing` (`axios`) · **JS:** `getTurnover`  
**Сигнатура в бандле:** `{params:{start:e}}`  

### 2.15 Чат, треды уроков и тикеты поддержки (`chat-api`, `WebSocket`) (40)

#### `GET` `/api/chat-api/chat/conversations` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `getConversations`  
Список диалогов (`limit`, `offset`).  
**Сигнатура в бандле:** `{ params: e }`  
**Query (пример Live):** `limit=12&offset=0`  
<details><summary><b>Live ответ (200) — схема и пример (из chat_widget.json)</b></summary>

**Структура:**
```json
{
  "items": [
    {
      "id": "int",
      "kind": "str",
      "status": "str",
      "created_by": "int",
      "identity_key": "str",
      "group_id": "NoneType",
      "individual_track_id": "NoneType",
      "title": "str",
      "avatar_url": "NoneType",
      "description": "NoneType",
      "is_pinned": "bool",
      "assignee_manager_id": "NoneType",
      "last_message_id": "NoneType",
      "last_message_at": "NoneType",
      "created_at": "str",
      "closed_at": "NoneType",
      "deleted_at": "NoneType",
      "deleted_by": "NoneType",
      "unread_count": "int",
      "thread_unread_count": "int",
      "current_user_notifications_enabled": "bool",
      "participants": [
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "items": [
    {
      "id": 98,
      "kind": "support",
      "status": "open",
      "created_by": 103,
      "identity_key": "support:103",
      "group_id": null,
      "individual_track_id": null,
      "title": "Поддержка ЮАЙТИ",
      "avatar_url": null,
      "description": null,
      "is_pinned": true,
      "assignee_manager_id": null,
      "last_message_id": null,
      "last_message_at": null,
      "created_at": "2026-08-14T11:52:49.557247Z",
      "closed_at": null,
      "deleted_at": null,
      "deleted_by": null,
      "unread_count": 0,
      "thread_unread_count": 0,
      "current_user_notifications_enabled": true,
      "participants": [
        {
          "id": 103,
          "role": "student",
          "roles": [
            "student"
          ],
          "username": "user_103",
          "team_id": "103",
          "display_name": "Пользователь #103",
          "short_display_name": "Пользователь #103",
          "avatar_url": null
        }
      ],
      "last_message": null,
      "current_user_permissions": [
  // ... [truncated]
```
</details>

#### `POST` `/api/chat-api/chat/conversations` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `createConversation`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/chat-api/chat/conversations/candidates` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getConversationCandidates`  
**Сигнатура в бандле:** `{ params: e }`  

#### `GET` `/api/chat-api/chat/conversations/lookup` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `lookupConversation`  
Поиск диалога по контексту (`group_id` и др.).  
**Сигнатура в бандле:** `{ params: e }`  
**Query (пример Live):** `group_id=76`  
<details><summary><b>Live ответ (200) — схема и пример (из students_103_learning_tracks_group_76.json)</b></summary>

**Структура:**
```json
{
  "conversation_id": "int"
}
```
**Образец (санитизирован):**
```json
{
  "conversation_id": 490
}
```
</details>

#### `DELETE` `/api/chat-api/chat/conversations/{e}` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `deleteConversation`  
**Сигнатура в бандле:** `{ params: t }`  

#### `GET` `/api/chat-api/chat/conversations/{e}` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `getConversation`  
<details><summary><b>Live ответ (200) — схема и пример (из chat_widget.json)</b></summary>

**Структура:**
```json
{
  "id": "int",
  "kind": "str",
  "status": "str",
  "created_by": "int",
  "identity_key": "str",
  "group_id": "int",
  "individual_track_id": "NoneType",
  "title": "str",
  "avatar_url": "NoneType",
  "description": "NoneType",
  "is_pinned": "bool",
  "assignee_manager_id": "NoneType",
  "last_message_id": "int",
  "last_message_at": "str",
  "created_at": "str",
  "closed_at": "str",
  "deleted_at": "NoneType",
  "deleted_by": "NoneType",
  "unread_count": "int",
  "thread_unread_count": "int",
  "current_user_notifications_enabled": "bool",
  "participants": [
    {
      "id": "int",
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "id": 91,
  "kind": "group",
  "status": "closed",
  "created_by": 97,
  "identity_key": "group:23",
  "group_id": 23,
  "individual_track_id": null,
  "title": "4 Сезона 2026. Параллель 6",
  "avatar_url": null,
  "description": null,
  "is_pinned": false,
  "assignee_manager_id": null,
  "last_message_id": 2279,
  "last_message_at": "2026-11-18T18:19:49.513616Z",
  "created_at": "2026-08-14T10:38:06.027623Z",
  "closed_at": "2026-11-20T13:12:13.165551Z",
  "deleted_at": null,
  "deleted_by": null,
  "unread_count": 0,
  "thread_unread_count": 0,
  "current_user_notifications_enabled": true,
  "participants": [
    {
      "id": 1,
      "role": "member",
      "platform_role": null,
      "username": "user_1",
      "team_id": "3",
      "display_name": "Пользователь #1",
      "avatar_url": null,
      "permissions": [
        "send_messages",
        "delete_own_messages",
        "delete_student_messages"
      ]
    },
    {
      "id": 97,
      "role": "member",
  // ... [truncated]
```
</details>

#### `GET` `/api/chat-api/chat/conversations/{e}/messages` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `getMessages, getThreadMessages`  
История сообщений диалога или треда (`limit`, `thread_root_id`, `before_id`).  
**Сигнатура в бандле:** `{ params: t }`  
**Query (пример Live):** `limit=30`  
<details><summary><b>Live ответ (200) — схема и пример (из chat_widget.json)</b></summary>

**Структура:**
```json
{
  "items": [
    {
      "id": "int",
      "conversation_id": "int",
      "kind": "str",
      "sender_id": "NoneType",
      "body": "str",
      "created_at": "str",
      "edited_at": "NoneType",
      "deleted_at": "NoneType",
      "client_msg_id": "NoneType",
      "sender": "NoneType",
      "reply_to_message_id": "NoneType",
      "reply_preview": "NoneType",
      "attachments": [],
      "thread_root_id": "NoneType",
      "thread": {
        "reply_count": "...",
        "last_reply_at": "...",
        "last_repliers": "...",
        "unread_count": "...",
        "is_following": "..."
      },
      "lesson": {
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "items": [
    {
      "id": 1116,
      "conversation_id": 490,
      "kind": "lesson_started",
      "sender_id": null,
      "body": "Урок начался: ОлПрактика lvl 4. Семестр I — 1. Моделирование",
      "created_at": "2026-10-12T17:39:24.803917Z",
      "edited_at": null,
      "deleted_at": null,
      "client_msg_id": null,
      "sender": null,
      "reply_to_message_id": null,
      "reply_preview": null,
      "attachments": [],
      "thread_root_id": null,
      "thread": {
        "reply_count": 0,
        "last_reply_at": null,
        "last_repliers": [],
        "unread_count": 0,
        "is_following": true
      },
      "lesson": {
        "session_id": 507,
        "lesson_id": 910,
        "title": "ОлПрактика lvl 4. Семестр I — 1. Моделирование",
        "start_time": "2026-09-17T15:45:00Z"
      },
      "reactions": [],
      "review": null
    },
    {
      "id": 1173,
      "conversation_id": 490,
      "kind": "lesson_started",
      "sender_id": null,
      "body": "Урок начался: ОлПрактика lvl 4. Семестр I — 2. Массивы и отрезки",
      "created_at": "2026-10-12T17:39:26.351478Z",
  // ... [truncated]
```
</details>

#### `POST` `/api/chat-api/chat/conversations/{e}/messages` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `sendMessage`  
Отправка текстового сообщения (JSON).  
**Сигнатура в бандле:** `t`  

#### `POST` `/api/chat-api/chat/conversations/{e}/messages/media` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `sendMessageWithMedia` · **Content-Type:** `multipart/form-data`  
Отправка сообщения с файлами/голосовым (`multipart/form-data`: `body`, `files`[], `voice`, `voice_duration_ms`, `reply_to_message_id`, `thread_root_id`, `client_msg_id`, `kind`, `lesson_session_id`, `task_id`).  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/chat-api/chat/conversations/{e}/messages/search` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `searchMessages`  
**Сигнатура в бандле:** `{ params: t }`  

#### `DELETE` `/api/chat-api/chat/conversations/{e}/messages/{t}` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `deleteMessage`  

#### `GET` `/api/chat-api/chat/conversations/{e}/messages/{t}` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `getMessage`  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_session_768_interactive.json)</b></summary>

**Структура:**
```json
{
  "id": "int",
  "conversation_id": "int",
  "kind": "str",
  "sender_id": "NoneType",
  "body": "str",
  "created_at": "str",
  "edited_at": "NoneType",
  "deleted_at": "NoneType",
  "client_msg_id": "NoneType",
  "sender": "NoneType",
  "reply_to_message_id": "NoneType",
  "reply_preview": "NoneType",
  "attachments": [],
  "thread_root_id": "NoneType",
  "thread": {
    "reply_count": "int",
    "last_reply_at": "NoneType",
    "last_repliers": [],
    "unread_count": "int",
    "is_following": "bool"
  },
  "lesson": {
    "session_id": "int",
    "lesson_id": "int",
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "id": 1229,
  "conversation_id": 490,
  "kind": "lesson_started",
  "sender_id": null,
  "body": "Урок начался: ОлПрактика lvl 4. Семестр I — 3. Частоты и множества",
  "created_at": "2026-10-12T17:39:28.148210Z",
  "edited_at": null,
  "deleted_at": null,
  "client_msg_id": null,
  "sender": null,
  "reply_to_message_id": null,
  "reply_preview": null,
  "attachments": [],
  "thread_root_id": null,
  "thread": {
    "reply_count": 0,
    "last_reply_at": null,
    "last_repliers": [],
    "unread_count": 0,
    "is_following": true
  },
  "lesson": {
    "session_id": 768,
    "lesson_id": 906,
    "title": "ОлПрактика lvl 4. Семестр I — 3. Частоты и множества",
    "start_time": "2026-10-01T15:45:00Z"
  },
  "reactions": [],
  "review": null
}
```
</details>

#### `PATCH` `/api/chat-api/chat/conversations/{e}/messages/{t}` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `editMessage`  
**Сигнатура в бандле:** `n`  

#### `DELETE` `/api/chat-api/chat/conversations/{e}/messages/{t}/reactions/{encodeURIComponent(n)}` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `removeReaction`  
Снять реакцию эмодзи.  

#### `PUT` `/api/chat-api/chat/conversations/{e}/messages/{t}/reactions/{encodeURIComponent(n)}` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `addReaction`  
Поставить реакцию эмодзи.  

#### `PATCH` `/api/chat-api/chat/conversations/{e}/notifications` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `updateConversationNotifications`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/chat-api/chat/conversations/{e}/participants` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getConversationParticipants`  

#### `POST` `/api/chat-api/chat/conversations/{e}/participants` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `addConversationParticipant`  
**Сигнатура в бандле:** `t`  

#### `DELETE` `/api/chat-api/chat/conversations/{e}/participants/{t}` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `removeConversationParticipant`  

#### `PATCH` `/api/chat-api/chat/conversations/{e}/participants/{t}/permissions` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `updateConversationParticipantPermissions`  
**Сигнатура в бандле:** `n`  

#### `PATCH` `/api/chat-api/chat/conversations/{e}/participants/{t}/role` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `updateConversationParticipantRole`  
**Сигнатура в бандле:** `n`  

#### `POST` `/api/chat-api/chat/conversations/{e}/read` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `markConversationRead`  
Отметка сообщений прочитанными (`{last_read_message_id}`).  
**Сигнатура в бандле:** `t`  
**Request Body (Live):**
```json
{
  "last_read_message_id": 2586
}
```
<details><summary><b>Live ответ (200) — схема и пример (из chat_widget.json)</b></summary>

**Структура:**
```json
{
  "id": "int",
  "kind": "str",
  "status": "str",
  "created_by": "int",
  "identity_key": "str",
  "group_id": "int",
  "individual_track_id": "NoneType",
  "title": "str",
  "avatar_url": "NoneType",
  "description": "NoneType",
  "is_pinned": "bool",
  "assignee_manager_id": "NoneType",
  "last_message_id": "int",
  "last_message_at": "str",
  "created_at": "str",
  "closed_at": "NoneType",
  "deleted_at": "NoneType",
  "deleted_by": "NoneType",
  "unread_count": "int",
  "thread_unread_count": "int",
  "current_user_notifications_enabled": "bool",
  "participants": [
    {
      "id": "int",
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "id": 490,
  "kind": "group",
  "status": "open",
  "created_by": 1,
  "identity_key": "group:76",
  "group_id": 76,
  "individual_track_id": null,
  "title": "ОлПрактика lvl 4 v1 A",
  "avatar_url": null,
  "description": null,
  "is_pinned": false,
  "assignee_manager_id": null,
  "last_message_id": 2586,
  "last_message_at": "2026-11-26T15:45:25.054864Z",
  "created_at": "2026-09-17T09:09:43.446446Z",
  "closed_at": null,
  "deleted_at": null,
  "deleted_by": null,
  "unread_count": 0,
  "thread_unread_count": 2,
  "current_user_notifications_enabled": true,
  "participants": [
    {
      "id": 1,
      "role": null,
      "roles": [
        "manager",
        "methodologist",
        "student"
      ],
      "username": "user_1",
      "team_id": "3",
      "display_name": "Пользователь #1",
      "short_display_name": "Пользователь #1",
      "avatar_url": null
    },
    {
      "id": 56,
      "role": "student",
  // ... [truncated]
```
</details>

#### `GET` `/api/chat-api/chat/conversations/{e}/reviews` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getConversationReviews`  
**Сигнатура в бандле:** `{ params: t }`  

#### `POST` `/api/chat-api/chat/conversations/{e}/status` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `updateConversationStatus`  
**Сигнатура в бандле:** `t`  

#### `POST` `/api/chat-api/chat/conversations/{e}/threads/{t}/read` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `markThreadRead`  
**Сигнатура в бандле:** `n`  

#### `GET` `/api/chat-api/chat/lesson-sessions/{e}/reviews` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `getLessonSessionReviews`  
Ревью преподавателя по сессии урока.  
<details><summary><b>Live ответ (200) — схема и пример (из lesson_session_768_interactive.json)</b></summary>

**Структура:**
```json
[]
```
**Образец (санитизирован):**
```json
[]
```
</details>

#### `GET` `/api/chat-api/chat/lesson-sessions/{e}/thread` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `getLessonSessionThread`  
Корневой тред обсуждения сессии урока.  
<details><summary><b>Live ответ (200) — схема и пример (из chat_widget.json)</b></summary>

**Структура:**
```json
{
  "conversation_id": "int",
  "root_message": {
    "id": "int",
    "conversation_id": "int",
    "kind": "str",
    "sender_id": "NoneType",
    "body": "str",
    "created_at": "str",
    "edited_at": "NoneType",
    "deleted_at": "NoneType",
    "client_msg_id": "NoneType",
    "sender": "NoneType",
    "reply_to_message_id": "NoneType",
    "reply_preview": "NoneType",
    "attachments": [],
    "thread_root_id": "NoneType",
    "thread": {
      "reply_count": "int",
      "last_reply_at": "NoneType",
      "last_repliers": [],
      "unread_count": "int",
      "is_following": "bool"
    },
    "lesson": {
  // ... [truncated]
```
**Образец (санитизирован):**
```json
{
  "conversation_id": 490,
  "root_message": {
    "id": 2586,
    "conversation_id": 490,
    "kind": "lesson_started",
    "sender_id": null,
    "body": "Урок начался: ОлПрактика lvl 4. Семестр I — 10. Границы допустимого: бинарный поиск и окна",
    "created_at": "2026-11-26T15:45:25.054864Z",
    "edited_at": null,
    "deleted_at": null,
    "client_msg_id": null,
    "sender": null,
    "reply_to_message_id": null,
    "reply_preview": null,
    "attachments": [],
    "thread_root_id": null,
    "thread": {
      "reply_count": 0,
      "last_reply_at": null,
      "last_repliers": [],
      "unread_count": 0,
      "is_following": true
    },
    "lesson": {
      "session_id": 1523,
      "lesson_id": 2099,
      "title": "ОлПрактика lvl 4. Семестр I — 10. Границы допустимого: бинарный поиск и окна",
      "start_time": "2026-11-26T15:45:00Z"
    },
    "reactions": [],
    "review": null
  }
}
```
</details>

#### `POST` `/api/chat-api/chat/lesson-sessions/{e}/thread` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `startLessonSessionThread`  

#### `GET` `/api/chat-api/chat/participant-roles` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getParticipantRoles`  

#### `GET` `/api/chat-api/chat/permissions` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getPermissions`  

#### `GET` `/api/chat-api/chat/realtime/session` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `getRealtimeSession`  
Получение WS URL, канала `chat:user:{id}` и токенов подключения/подписки Centrifugo.  
<details><summary><b>Live ответ (200) — схема и пример (из camps.json)</b></summary>

**Структура:**
```json
{
  "transport_mode": "str",
  "centrifugo_ws_url": "str",
  "centrifugo_channel": "str",
  "centrifugo_connection_token": "str",
  "centrifugo_subscription_token": "str",
  "token_expires_at": "str",
  "features": {
    "lesson_started": "bool",
    "track_chats": "bool"
  }
}
```
**Образец (санитизирован):**
```json
{
  "transport_mode": "centrifugo",
  "centrifugo_ws_url": "wss://youit-edu.ru/connection/websocket",
  "centrifugo_channel": "chat:user:103",
  "centrifugo_connection_token": "<REDACTED_JWT>",
  "centrifugo_subscription_token": "<REDACTED_JWT>",
  "token_expires_at": "2026-11-26T20:26:54.908713Z",
  "features": {
    "lesson_started": true,
    "track_chats": true
  }
}
```
</details>

#### `GET` `/api/chat-api/chat/support` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getSupportChat`  

#### `GET` `/api/chat-api/chat/support/ticket-categories` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getSupportTicketCategories`  

#### `GET` `/api/chat-api/chat/support/tickets` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getSupportTickets`  
**Сигнатура в бандле:** `{ params: e }`  

#### `POST` `/api/chat-api/chat/support/tickets` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `createSupportTicket`  
**Сигнатура в бандле:** `e`  

#### `GET` `/api/chat-api/chat/support/tickets/{e}` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `getSupportTicket`  

#### `POST` `/api/chat-api/chat/support/tickets/{e}/close` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `closeSupportTicket`  

#### `POST` `/api/chat-api/chat/support/tickets/{e}/reopen` [Статический контракт]
**Сервис:** `Chat` (`axios`) · **JS:** `reopenSupportTicket`  

#### `GET` `/api/chat-api/chat/unread-summary` [Проверено Live: 200]
**Сервис:** `Chat` (`axios`) · **JS:** `getUnreadSummary`  
Счётчики непрочитанных сообщений (`unread_count`, `thread_unread_count`).  
<details><summary><b>Live ответ (200) — схема и пример (из camps.json)</b></summary>

**Структура:**
```json
{
  "unread_count": "int",
  "thread_unread_count": "int"
}
```
**Образец (санитизирован):**
```json
{
  "unread_count": 0,
  "thread_unread_count": 2
}
```
</details>

#### `WS` `wss://youit-edu.ru/connection/websocket` [Статический контракт]
**Сервис:** `Realtime WS` (`websocket`) · **JS:** `qse (Centrifugo v5 JSON)`  
Двусторонний JSON-протокол Centrifugo v5.4.9.  
**Сигнатура в бандле:** `connect / subscribe / {} ping frames, channel chat:user:{userId}`  

### 2.16 Уведомления (`notifications-api`) (5)

#### `GET` `/notifications-api/notifications` [Проверено Live: 200]
**Сервис:** `Notifications` (`axios`) · **JS:** `getList`  
Список уведомлений (`page`, `page_size`, `read`, `category`, `type`, `group_id`, `order`, `camp_id`, `teacher_id`, `individual_track_id`).  
**Сигнатура в бандле:** `{ params: e }`  
**Query (пример Live):** `page=1&page_size=20`  
<details><summary><b>Live ответ (200) — схема и пример (из notifications.json)</b></summary>

**Структура:**
```json
{
  "total": "int",
  "page": "int",
  "page_size": "int",
  "items": [
    {
      "id": "int",
      "date": "str",
      "is_read": "bool",
      "type": "str",
      "context": {
        "lessonId": "...",
        "sessionId": "...",
        "startsAt": "...",
        "groupId": "...",
        "groupName": "...",
        "campId": "...",
        "subjectName": "...",
        "teacherId": "..."
      }
    }
  ]
}
```
**Образец (санитизирован):**
```json
{
  "total": 17,
  "page": 1,
  "page_size": 20,
  "items": [
    {
      "id": 61043,
      "date": "2026-11-26T14:11:26.848885Z",
      "is_read": true,
      "type": "nearest_lesson_reminder",
      "context": {
        "lessonId": 2099,
        "sessionId": 1523,
        "startsAt": "2026-11-26T15:45:00Z",
        "groupId": 76,
        "groupName": "ОлПрактика lvl 4 v1 A",
        "campId": null,
        "subjectName": "ОлПрактика lvl 4. Семестр I — 10. Границы допустимого: бинарный поиск и окна",
        "teacherId": 1
      }
    },
    {
      "id": 57728,
      "date": "2026-11-19T13:57:40.106220Z",
      "is_read": true,
      "type": "nearest_lesson_reminder",
      "context": {
        "lessonId": 2098,
        "sessionId": 1345,
        "startsAt": "2026-11-19T15:45:00Z",
        "groupId": 76,
        "groupName": "ОлПрактика lvl 4 v1 A",
        "campId": null,
        "subjectName": "ОлПрактика lvl 4. Семестр I — 9. Перестановки и очереди при ограниченных действиях",
        "teacherId": 1
      }
    },
    {
      "id": 52997,
      "date": "2026-11-12T13:46:36.978495Z",
  // ... [truncated]
```
</details>

#### `POST` `/notifications-api/notifications/read_all` [Статический контракт]
**Сервис:** `Notifications` (`axios`) · **JS:** `markAllAsRead`  
Отметить все уведомления прочитанными.  

#### `GET` `/notifications-api/notifications/stream` [Статический контракт]
**Сервис:** `Notifications` (`fetch-sse`) · **JS:** `sie (notifications SSE)` · **Response:** `text/event-stream`  
SSE-стрим обновлений уведомлений (`event: unread_count_updated`, `{unread_count}`).  
**Сигнатура в бандле:** `{credentials:"include",signal}`  

#### `GET` `/notifications-api/notifications/unread_count` [Проверено Live: 200]
**Сервис:** `Notifications` (`axios`) · **JS:** `getUnreadCount`  
Количество непрочитанных системных уведомлений.  
<details><summary><b>Live ответ (200) — схема и пример (из camps.json)</b></summary>

**Структура:**
```json
{
  "unread_count": "int"
}
```
**Образец (санитизирован):**
```json
{
  "unread_count": 14
}
```
</details>

#### `POST` `/notifications-api/notifications/{e}/read` [Статический контракт]
**Сервис:** `Notifications` (`axios`) · **JS:** `markAsRead`  
Отметить конкретное уведомление прочитанным.  

### 2.17 Отчёты, справочники, FAQ и телеметрия (`reports`, `subjects`, `education`, `faq`, `client-errors`, `S3`) (34)

#### `POST` `/api/client-errors` [Статический контракт]
**Сервис:** `Main` (`sendBeacon/fetch`) · **JS:** `hF (client error telemetry)` · **Headers:** `Content-Type`  
Отправка клиентских ошибок/crash-логов через `navigator.sendBeacon` или `fetch`.  
**Сигнатура в бандле:** `JSON payload (componentStack / error), {credentials:"same-origin",keepalive:true}`  

#### `GET` `/api/education/cities` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getEducationsByCities`  
**Сигнатура в бандле:** `{ params: { page: e?.page ?? 1, page_size: e?.page_size ?? 12, search: e?.search ?? void 0, region_id: e?.region_id ?? void 0 } }`  

#### `GET` `/api/education/institutions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getEducationInstitutions`  
**Сигнатура в бандле:** `{ params: e }`  

#### `GET` `/api/education/regions` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getEducationsByRegions`  

#### `GET` `/api/faq/admin/categories` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAdminCategories`  
**Сигнатура в бандле:** `{params:e}`  

#### `POST` `/api/faq/admin/categories` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createCategory`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/faq/admin/categories/reorder` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `reorderCategories`  
**Сигнатура в бандле:** `{ordered_ids:e}`  

#### `POST` `/api/faq/admin/categories/{e.categoryId}/subcategories/reorder` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `reorderSubcategories`  
**Сигнатура в бандле:** `{ordered_ids:e.orderedIds}`  

#### `DELETE` `/api/faq/admin/categories/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteCategory`  

#### `PATCH` `/api/faq/admin/categories/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateCategory`  
**Сигнатура в бандле:** `a`  

#### `GET` `/api/faq/admin/pages` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAdminPages`  
**Сигнатура в бандле:** `{params:{category_id:e?.category_id??void 0,subcategory_id:e?.subcategory_id??void 0,include_archived:e?.include_archived??!1}}`  

#### `POST` `/api/faq/admin/pages` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createPage`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/faq/admin/pages/{a}/inline-media/batch` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `uploadInlineMediaBatch` · **Content-Type:** `multipart/form-data`  
**Сигнатура в бандле:** `n`  

#### `DELETE` `/api/faq/admin/pages/{e.pageId}/inline-media/batch` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteInlineMediaBatch`  
**Сигнатура в бандле:** `{data:{items:s}}`  

#### `DELETE` `/api/faq/admin/pages/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deletePage`  

#### `PATCH` `/api/faq/admin/pages/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updatePage`  
**Сигнатура в бандле:** `a`  

#### `GET` `/api/faq/admin/subcategories` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAdminSubcategories`  
**Сигнатура в бандле:** `{params:{category_id:e?.category_id??void 0,include_archived:e?.include_archived??!1}}`  

#### `POST` `/api/faq/admin/subcategories` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createSubcategory`  
**Сигнатура в бандле:** `e`  

#### `POST` `/api/faq/admin/subcategories/{e.subcategoryId}/pages/reorder` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `reorderPages`  
**Сигнатура в бандле:** `{ordered_ids:e.orderedIds}`  

#### `DELETE` `/api/faq/admin/subcategories/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteSubcategory`  

#### `PATCH` `/api/faq/admin/subcategories/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateSubcategory`  
**Сигнатура в бандле:** `a`  

#### `GET` `/api/faq/categories` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getCategories`  
Дерево категорий и подразделов FAQ.  
**Сигнатура в бандле:** `{params:{search:e?.search?.trim()||void 0}}`  
<details><summary><b>Live ответ (200) — схема и пример (из faq.json)</b></summary>

**Структура:**
```json
[
  {
    "id": "int",
    "title": "str",
    "description": "NoneType",
    "icon_name": "str",
    "order": "int",
    "subcategories": [
      {
        "id": "...",
        "category_id": "...",
        "title": "...",
        "description": "...",
        "order": "...",
        "pages_count": "...",
        "pages": "..."
      }
    ]
  }
]
```
**Образец (санитизирован):**
```json
[
  {
    "id": 1,
    "title": "Добро пожаловать",
    "description": null,
    "icon_name": "settings",
    "order": 0,
    "subcategories": [
      {
        "id": 1,
        "category_id": 1,
        "title": "Релиз платформы",
        "description": null,
        "order": 0,
        "pages_count": 1,
        "pages": [
          {
            "id": 1,
            "subcategory_id": 1,
            "title": "Когда релиз?",
            "order": 0,
            "match_count": null
          }
        ]
      }
    ]
  }
]
```
</details>

#### `GET` `/api/faq/pages` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getPages`  
**Сигнатура в бандле:** `{params:{category_id:e?.category_id??void 0,subcategory_id:e?.subcategory_id??void 0,q:e?.q?.trim()||void 0,page:e?.page??1,page_size:e?.page_size??10}}`  

#### `GET` `/api/faq/pages/{e}` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getPage`  
Статья FAQ (TipTap/ProseMirror JSON + `plain_text`).  
<details><summary><b>Live ответ (200) — схема и пример (из faq_page_1.json)</b></summary>

**Структура:**
```json
{
  "id": "int",
  "category_id": "int",
  "subcategory_id": "int",
  "title": "str",
  "content": {
    "type": "str",
    "content": [
      {
        "type": "...",
        "attrs": "...",
        "content": "..."
      }
    ]
  },
  "plain_text": "str",
  "order": "int",
  "published_at": "str",
  "updated_at": "str"
}
```
**Образец (санитизирован):**
```json
{
  "id": 1,
  "category_id": 1,
  "subcategory_id": 1,
  "title": "Когда релиз?",
  "content": {
    "type": "doc",
    "content": [
      {
        "type": "paragraph",
        "attrs": {
          "textAlign": null
        },
        "content": [
          {
            "type": "text",
            "marks": [
              {
                "type": "bold"
              }
            ],
            "text": "Пока тут пусто..."
          },
          {
            "type": "text",
            "text": " Cледите за новостями и будьте на связи!"
          }
        ]
      }
    ]
  },
  "plain_text": "Пока тут пусто... Cледите за новостями и будьте на связи!",
  "order": 0,
  "published_at": "2026-05-30T18:31:48.279365Z",
  "updated_at": "2026-05-30T18:31:48.280319Z"
}
```
</details>

#### `GET` `/api/faq/pages/{pageId}/inline-media/{mediaId}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **Response:** `arraybuffer`  
**Сигнатура в бандле:** `{responseType:"arraybuffer"}`  

#### `GET` `/api/reports/` [Проверено Live: 200]
**Сервис:** `Main` (`axios`) · **JS:** `getAllReports`  
Список отчётов (`statuses`, `include_completed`, `page`, `page_size`).  
**Сигнатура в бандле:** `{ params: di(e, { removeEmptyString: !0 }), paramsSerializer: VQ }`  
**Query (пример Live):** `statuses=checking&statuses=editing&include_completed=false`  
<details><summary><b>Live ответ (200) — схема и пример (из reports.json)</b></summary>

**Структура:**
```json
{
  "total": "int",
  "page": "int",
  "page_size": "int",
  "items": []
}
```
**Образец (санитизирован):**
```json
{
  "total": 0,
  "page": 1,
  "page_size": 10,
  "items": []
}
```
</details>

#### `POST` `/api/reports/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createReport`  
**Сигнатура в бандле:** `e, { params: t }`  

#### `GET` `/api/reports/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getReport`  
**Сигнатура в бандле:** `{ params: t }`  

#### `PATCH` `/api/reports/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateReport`  
**Сигнатура в бандле:** `t`  

#### `GET` `/api/subjects/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `getAllSubjects`  

#### `POST` `/api/subjects/` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `createSubjects`  
**Сигнатура в бандле:** `{ name: e }`  

#### `DELETE` `/api/subjects/{e}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `deleteSubjects`  

#### `PUT` `/api/subjects/{t}` [Статический контракт]
**Сервис:** `Main` (`axios`) · **JS:** `updateSubjects`  
**Сигнатура в бандле:** `e`  

#### `POST` `<presigned.url>` [Статический контракт]
**Сервис:** `External S3` (`fetch-presigned`) · **JS:** `p (presigned multipart upload)` · **Content-Type:** `multipart/form-data` · **Response:** `empty`  
Прямая загрузка файлов на S3/object storage по presigned полям (`FormData`).  
**Сигнатура в бандле:** `FormData(presigned.fields + file)`  

---
## 3. Маппинг экранов UI на подтверждённые вызовы API

#### Профиль / Главная (`/?profile_tab=personal`)
| Метод | Endpoint | Назначение |
|---|---|---|
| `GET` | `/api/auth/session` | Проверка сессии и активной роли |
| `GET` | `/api/users/me` | Загрузка профиля текущего пользователя |
| `GET` | `/notifications-api/notifications/unread_count` | Счётчик непрочитанных уведомлений |
| `GET` | `/notifications-api/notifications?page=1&page_size=10` | Начальный список уведомлений |
| `GET` | `/notifications-api/notifications/stream` | SSE-подписка на счётчик уведомлений |
| `GET` | `/api/chat-api/chat/unread-summary` | Счётчик непрочитанных чатов и тредов |
| `GET` | `/api/chat-api/chat/realtime/session` | Инициализация WebSocket Centrifugo |
| `GET` | `/api/users/{id}/educations` | Вкладка «Образование» |
| `GET` | `/api/auth/sessions` | Вкладка «Безопасность» |

#### Расписание (`/schedule`)
| Метод | Endpoint | Назначение |
|---|---|---|
| `GET` | `/api/users/{id}/calendar?month_offset=0&lesson_type=Все&timezone=Europe/Moscow` | Календарь занятий (месяц/неделя) |
| `GET` | `/api/users/{id}/debts?debt_types[]=homework&debt_types[]=gradebook` | Бейджи задолженностей |

#### Мои занятия (`/lessons`, `/students/{id}/learning-tracks/group/{groupId}`)
| Метод | Endpoint | Назначение |
|---|---|---|
| `GET` | `/api/users/{id}/learning-tracks/overview?status=active` | Список активных учебных треков |
| `GET` | `/api/chat-api/chat/conversations/lookup?group_id={groupId}` | Поиск группового чата трека |
| `GET` | `/api/learning-tracks/{trackType}/{trackId}` | Детали трека (для страницы трека) |
| `GET` | `/api/learning-tracks/{trackType}/{trackId}/sessions` | Сессии уроков в треке |

#### Сессия урока (`/lesson-sessions/{sessionId}`)
| Метод | Endpoint | Назначение |
|---|---|---|
| `GET` | `/api/lesson-sessions/{sessionId}` | Контекст сессии, `assignment`, `lesson_id`, блоки/слайды |
| `GET` | `/api/chat-api/chat/lesson-sessions/{sessionId}/thread` | Корневой тред обсуждения урока |
| `GET` | `/api/chat-api/chat/lesson-sessions/{sessionId}/reviews` | Ревью преподавателя |
| `GET` | `/api/problems/{problemId}?lesson_id={lessonId}&scope=group:{groupId}` | Условие и примеры задачи |
| `GET` | `/api/lessons/{lessonId}/tasks/{taskId}/submissions?lesson_assignment_id={aid}&session_id={sid}&page=1&page_size=10&test_submit=false&only_my=true` | Мои посылки по задаче |
| `POST` | `/api/contests/{contestId}/submit` | Отправка решения задачи (`FormData`, `?scope=...`) |
| `GET` | `/api/contests/{contestId}/submissions/stream?submission_id={subId}` | SSE-обновления статуса проверки посылки |
| `POST` | `/api/lessons/blocks/{blockId}/runs` | Запуск кода в локальном/серверном раннере |
| `GET` | `/api/lessons/{lessonId}/tasks?lesson_assignment_id={aid}&session_id={sid}` | Вкладка «Задачи урока» |
| `GET` | `/api/lessons/{lessonId}/results?lesson_assignment_id={aid}&session_id={sid}` | Вкладка «Результаты» |
| `GET` | `/api/lessons/{lessonId}/submissions?page=1&page_size=50&lesson_assignment_id={aid}&session_id={sid}` | Вкладка «Посылки» |
| `GET` | `/api/lessons/{lessonId}/statistics?lesson_assignment_id={aid}&session_id={sid}` | Вкладка «Статистика» |
| `GET` | `/api/chat-api/chat/conversations/{convId}/messages?limit=30&thread_root_id={rootId}` | Вкладка «Обсуждение» (сообщения треда) |

#### Самообучение (`/courses`)
| Метод | Endpoint | Назначение |
|---|---|---|
| `GET` | `/api/course-enrollments/my` | Мои активные курсы |
| `POST` | `/api/course-enrollments/access-codes/redeem` | Модалка «Ввести код» (активация доступа) |

#### Домашние задания (`/homeworks`)
| Метод | Endpoint | Назначение |
|---|---|---|
| `GET` | `/api/homeworks/?status=pending&page=1&page_size=12` | Вкладка «Активные» |
| `GET` | `/api/homeworks/?status=debt&page=1&page_size=12` | Вкладка «Долги» |
| `GET` | `/api/homeworks/?status=completed&page=1&page_size=12` | Вкладка «Архив» |
| `GET` | `/api/homeworks/statistics` | Сводная статистика ДЗ |
| `GET` | `/api/users/{id}/debts?debt_types[]=homework` | Счётчик долгов по ДЗ |
| `POST` | `/api/homeworks/{homeworkId}/submit` | Отправка решения ДЗ (`FormData`) |

#### Цели (`/goals`)
| Метод | Endpoint | Назначение |
|---|---|---|
| `GET` | `/api/goals?month=11&year=2026&source=student|parent|staff` | Цели по источнику |
| `GET` | `/api/goals/olympiads` | Олимпиадные цели |
| `POST` | `/api/goals/` | Создание новой цели |
| `PUT` | `/api/goals/{id}` | Редактирование цели |

#### Отчёты (`/reports`), FAQ (`/faq`), Быстрый чат (`/__chat__`)
| Метод | Endpoint | Назначение |
|---|---|---|
| `GET` | `/api/reports/?statuses=checking&statuses=editing&include_completed=false` | Актуальные отчёты |
| `GET` | `/api/faq/categories` | Категории базы знаний |
| `GET` | `/api/faq/pages/{id}` | Статья FAQ |
| `GET` | `/api/chat-api/chat/conversations?limit=12&offset=0` | Список диалогов |
| `GET` | `/api/chat-api/chat/conversations/{id}/messages?limit=30` | История сообщений |
| `POST` | `/api/chat-api/chat/conversations/{id}/read` | Отметка прочтения |

---
## 4. Полный каталог всех эндпоинтов из JS-бандлов (423 шт.)

| # | Метод | Сервис | Транспорт | Полный путь | JS-обёртки | Content / Response | Источник |
|---|---|---|---|---|---|---|---|
| 1 | `POST` | Main | `axios` | `/api/auth/login` | `—` | `application/x-www-form-urlencoded / json` | `index.pretty.js` |
| 2 | `POST` | Main | `axios` | `/api/auth/logout` | `—` | `application/json / json` | `index.pretty.js` |
| 3 | `POST` | Main | `axios` | `/api/auth/password-reset/confirm` | `—` | `application/json / json` | `index.pretty.js` |
| 4 | `POST` | Main | `axios` | `/api/auth/password-reset/request` | `—` | `application/json / json` | `index.pretty.js` |
| 5 | `POST` | Main | `axios` | `/api/auth/refresh_token` | `—` | `application/json / json` | `index.pretty.js` |
| 6 | `GET` | Main | `axios` | `/api/auth/session` | `getRoleSession` | `— / json` | `index.pretty.js` |
| 7 | `GET` | Main | `axios` | `/api/auth/sessions` | `getSessions` | `— / json` | `index.pretty.js` |
| 8 | `DELETE` | Main | `axios` | `/api/auth/sessions/{e}` | `revokeSession` | `application/json / json` | `index.pretty.js` |
| 9 | `POST` | Main | `axios` | `/api/auth/switch-role` | `switchRole` | `application/json / json` | `index.pretty.js` |
| 10 | `POST` | Main | `axios` | `/api/auth/users/{e}/password-reset` | `resetPasswordByManager` | `application/json / json` | `index.pretty.js` |
| 11 | `GET` | Main | `axios` | `/api/calendar/conference-rooms` | `getConferenceRooms` | `— / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 12 | `POST` | Main | `axios` | `/api/calendar/conference-rooms` | `createConferenceRoom` | `application/json / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 13 | `PATCH` | Main | `axios` | `/api/calendar/conference-rooms/{e.roomId}` | `updateConferenceRoom` | `application/json / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 14 | `POST` | Main | `axios` | `/api/calendar/conflicts/preview` | `previewConflicts` | `application/json / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 15 | `GET` | Main | `axios` | `/api/calendar/events` | `getEvents` | `— / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 16 | `POST` | Main | `axios` | `/api/calendar/events` | `createEvent` | `application/json / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 17 | `PATCH` | Main | `axios` | `/api/calendar/events/{e.eventId}` | `updateEvent` | `application/json / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 18 | `POST` | Main | `axios` | `/api/calendar/events/{e.eventId}/{e.action}` | `runEventAction` | `application/json / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 19 | `GET` | Main | `axios` | `/api/calendar/events/{e}` | `getEvent` | `— / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 20 | `GET` | Main | `axios` | `/api/calendar/events/{e}/changes` | `getChanges` | `— / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 21 | `GET` | Main | `axios` | `/api/calendar/layers` | `getLayers` | `— / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 22 | `GET` | Main | `axios` | `/api/calendar/rates/{e.ownerType}/{e.ownerId}/{e.teacherId}` | `getTrackRates` | `— / json` | `useGetCalendarEvents-PL4u0OVS.js` |
| 23 | `GET` | Main | `axios` | `/api/camps/` | `getAllCamps` | `— / json` | `api-DyV9DQLN.js` |
| 24 | `POST` | Main | `axios` | `/api/camps/` | `createCamp` | `application/json / json` | `api-DyV9DQLN.js` |
| 25 | `DELETE` | Main | `axios` | `/api/camps/{e}` | `deleteCampById` | `application/json / json` | `api-DyV9DQLN.js` |
| 26 | `GET` | Main | `axios` | `/api/camps/{e}` | `getCampById` | `— / json` | `api-DyV9DQLN.js` |
| 27 | `PATCH` | Main | `axios` | `/api/camps/{e}` | `updateCamp` | `application/json / json` | `api-DyV9DQLN.js` |
| 28 | `POST` | Main | `axios` | `/api/camps/{e}/groups/` | `createCampByGroups` | `application/json / json` | `index.pretty.js` |
| 29 | `GET` | Main | `axios` | `/api/camps/{e}/intensive/reports` | `getIntensiveCampReports` | `— / json` | `api-DyV9DQLN.js` |
| 30 | `GET` | Main | `axios` | `/api/camps/{t}/groups/` | `getGroupByCampById` | `— / json` | `index.pretty.js` |
| 31 | `DELETE` | Main | `axios` | `/api/camps/{t}/groups/{n}` | `deleteCampGroupById` | `application/json / json` | `index.pretty.js` |
| 32 | `PATCH` | Main | `axios` | `/api/camps/{t}/groups/{n}` | `updateCampGroupById` | `application/json / json` | `index.pretty.js` |
| 33 | `DELETE` | Main | `axios` | `/api/camps/{t}/groups/{n}/participants/{r}` | `removeCampParticipantByGroup` | `application/json / json` | `index.pretty.js` |
| 34 | `POST` | Main | `axios` | `/api/camps/{t}/groups/{n}/participants/{r}` | `addCampParticipantByGroup` | `application/json / json` | `index.pretty.js` |
| 35 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations` | `getConversations` | `— / json` | `index.pretty.js` |
| 36 | `POST` | Chat | `axios` | `/api/chat-api/chat/conversations` | `createConversation` | `application/json / json` | `index.pretty.js` |
| 37 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations/candidates` | `getConversationCandidates` | `— / json` | `index.pretty.js` |
| 38 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations/lookup` | `lookupConversation` | `— / json` | `index.pretty.js` |
| 39 | `DELETE` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}` | `deleteConversation` | `application/json / json` | `index.pretty.js` |
| 40 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}` | `getConversation` | `— / json` | `index.pretty.js` |
| 41 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages` | `getMessages, getThreadMessages` | `— / json` | `index.pretty.js` |
| 42 | `POST` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages` | `sendMessage` | `application/json / json` | `index.pretty.js` |
| 43 | `POST` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages/media` | `sendMessageWithMedia` | `multipart/form-data / json` | `index.pretty.js` |
| 44 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages/search` | `searchMessages` | `— / json` | `index.pretty.js` |
| 45 | `DELETE` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages/{t}` | `deleteMessage` | `application/json / json` | `index.pretty.js` |
| 46 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages/{t}` | `getMessage` | `— / json` | `index.pretty.js` |
| 47 | `PATCH` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages/{t}` | `editMessage` | `application/json / json` | `index.pretty.js` |
| 48 | `DELETE` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages/{t}/reactions/{encodeURIComponent(n)}` | `removeReaction` | `application/json / json` | `index.pretty.js` |
| 49 | `PUT` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/messages/{t}/reactions/{encodeURIComponent(n)}` | `addReaction` | `application/json / json` | `index.pretty.js` |
| 50 | `PATCH` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/notifications` | `updateConversationNotifications` | `application/json / json` | `index.pretty.js` |
| 51 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/participants` | `getConversationParticipants` | `— / json` | `index.pretty.js` |
| 52 | `POST` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/participants` | `addConversationParticipant` | `application/json / json` | `index.pretty.js` |
| 53 | `DELETE` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/participants/{t}` | `removeConversationParticipant` | `application/json / json` | `index.pretty.js` |
| 54 | `PATCH` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/participants/{t}/permissions` | `updateConversationParticipantPermissions` | `application/json / json` | `index.pretty.js` |
| 55 | `PATCH` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/participants/{t}/role` | `updateConversationParticipantRole` | `application/json / json` | `index.pretty.js` |
| 56 | `POST` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/read` | `markConversationRead` | `application/json / json` | `index.pretty.js` |
| 57 | `GET` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/reviews` | `getConversationReviews` | `— / json` | `index.pretty.js` |
| 58 | `POST` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/status` | `updateConversationStatus` | `application/json / json` | `index.pretty.js` |
| 59 | `POST` | Chat | `axios` | `/api/chat-api/chat/conversations/{e}/threads/{t}/read` | `markThreadRead` | `application/json / json` | `index.pretty.js` |
| 60 | `GET` | Chat | `axios` | `/api/chat-api/chat/lesson-sessions/{e}/reviews` | `getLessonSessionReviews` | `— / json` | `index.pretty.js` |
| 61 | `GET` | Chat | `axios` | `/api/chat-api/chat/lesson-sessions/{e}/thread` | `getLessonSessionThread` | `— / json` | `index.pretty.js` |
| 62 | `POST` | Chat | `axios` | `/api/chat-api/chat/lesson-sessions/{e}/thread` | `startLessonSessionThread` | `application/json / json` | `index.pretty.js` |
| 63 | `GET` | Chat | `axios` | `/api/chat-api/chat/participant-roles` | `getParticipantRoles` | `— / json` | `index.pretty.js` |
| 64 | `GET` | Chat | `axios` | `/api/chat-api/chat/permissions` | `getPermissions` | `— / json` | `index.pretty.js` |
| 65 | `GET` | Chat | `axios` | `/api/chat-api/chat/realtime/session` | `getRealtimeSession` | `— / json` | `index.pretty.js` |
| 66 | `GET` | Chat | `axios` | `/api/chat-api/chat/support` | `getSupportChat` | `— / json` | `index.pretty.js` |
| 67 | `GET` | Chat | `axios` | `/api/chat-api/chat/support/ticket-categories` | `getSupportTicketCategories` | `— / json` | `index.pretty.js` |
| 68 | `GET` | Chat | `axios` | `/api/chat-api/chat/support/tickets` | `getSupportTickets` | `— / json` | `index.pretty.js` |
| 69 | `POST` | Chat | `axios` | `/api/chat-api/chat/support/tickets` | `createSupportTicket` | `application/json / json` | `index.pretty.js` |
| 70 | `GET` | Chat | `axios` | `/api/chat-api/chat/support/tickets/{e}` | `getSupportTicket` | `— / json` | `index.pretty.js` |
| 71 | `POST` | Chat | `axios` | `/api/chat-api/chat/support/tickets/{e}/close` | `closeSupportTicket` | `application/json / json` | `index.pretty.js` |
| 72 | `POST` | Chat | `axios` | `/api/chat-api/chat/support/tickets/{e}/reopen` | `reopenSupportTicket` | `application/json / json` | `index.pretty.js` |
| 73 | `GET` | Chat | `axios` | `/api/chat-api/chat/unread-summary` | `getUnreadSummary` | `— / json` | `index.pretty.js` |
| 74 | `POST` | Main | `sendBeacon/fetch` | `/api/client-errors` | `hF (client error telemetry)` | `application/json / json` | `index.pretty.js` |
| 75 | `GET` | Main | `axios` | `/api/contests/submissions/queue` | `getSubmissionQueue` | `— / json` | `api-YS3-Qi_s.js` |
| 76 | `GET` | Main | `fetch-sse` | `/api/contests/{contestId}/submissions/stream` | `Pi (submission status SSE)` | `— / text/event-stream` | `CodeEditorExecutableWidget-D4pOZ9X5.js` |
| 77 | `GET` | Main | `axios` | `/api/contests/{e}/submissions/{s}` | `getSubmission` | `— / json` | `api-YS3-Qi_s.js` |
| 78 | `GET` | Main | `axios` | `/api/contests/{e}/submissions/{s}/details` | `getSubmissionDetails` | `— / json` | `api-YS3-Qi_s.js` |
| 79 | `POST` | Main | `axios` | `/api/contests/{e}/submit` | `submitContest` | `multipart/form-data / json` | `api-YS3-Qi_s.js` |
| 80 | `GET` | Main | `axios` | `/api/course-avatar-templates` | `getTemplatesCourses` | `— / json` | `index.pretty.js` |
| 81 | `GET` | Main | `axios` | `/api/course-enrollments/` | `getAll` | `— / json` | `index.pretty.js` |
| 82 | `POST` | Main | `axios` | `/api/course-enrollments/` | `create` | `application/json / json` | `index.pretty.js` |
| 83 | `POST` | Main | `axios` | `/api/course-enrollments/access-codes/redeem` | `redeemAccessCode` | `application/json / json` | `index.pretty.js` |
| 84 | `GET` | Main | `axios` | `/api/course-enrollments/invitations/unassigned` | `getUnassigned` | `— / json` | `index.pretty.js` |
| 85 | `POST` | Main | `axios` | `/api/course-enrollments/invitations/unassigned` | `saveUnassigned` | `application/json / json` | `index.pretty.js` |
| 86 | `POST` | Main | `axios` | `/api/course-enrollments/invitations/unassigned/{e.inviteId}/code` | `shareInvite` | `application/json / json` | `index.pretty.js` |
| 87 | `GET` | Main | `axios` | `/api/course-enrollments/my` | `getMy` | `— / json` | `index.pretty.js` |
| 88 | `GET` | Main | `axios` | `/api/course-enrollments/students` | `getStudents` | `— / json` | `index.pretty.js` |
| 89 | `POST` | Main | `axios` | `/api/course-enrollments/{e.enrollmentId}/invitation` | `shareInvite` | `application/json / json` | `index.pretty.js` |
| 90 | `GET` | Main | `axios` | `/api/course-enrollments/{e}` | `getById` | `— / json` | `index.pretty.js` |
| 91 | `PATCH` | Main | `axios` | `/api/course-enrollments/{e}` | `update` | `application/json / json` | `index.pretty.js` |
| 92 | `GET` | Main | `axios` | `/api/course-enrollments/{e}/lessons/{t}/content` | `getLessonContent` | `— / json` | `index.pretty.js` |
| 93 | `PATCH` | Main | `axios` | `/api/course-enrollments/{e}/lessons/{t}/progress` | `updateLessonProgress` | `application/json / json` | `index.pretty.js` |
| 94 | `GET` | Main | `axios` | `/api/courses/` | `getAllCourses` | `— / json` | `index.pretty.js` |
| 95 | `POST` | Main | `axios` | `/api/courses/` | `createCourse` | `application/json / json` | `index.pretty.js` |
| 96 | `GET` | Main | `axios` | `/api/courses/{e}` | `getCourseById, getCurrentCourse` | `— / json` | `index.pretty.js` |
| 97 | `POST` | Main | `axios` | `/api/courses/{e}/forks` | `forkCourse` | `application/json / json` | `index.pretty.js` |
| 98 | `GET` | Main | `axios` | `/api/courses/{e}/lessons` | `getCourseLessons` | `— / json` | `index.pretty.js` |
| 99 | `DELETE` | Main | `axios` | `/api/courses/{e}/lessons/{t}` | `deleteLessonByCourse` | `application/json / json` | `index.pretty.js` |
| 100 | `GET` | Main | `axios` | `/api/courses/{e}/materials.zip` | `downloadMaterials` | `— / blob` | `index.pretty.js` |
| 101 | `PATCH` | Main | `axios` | `/api/courses/{t}` | `updateCourse` | `application/json / json` | `index.pretty.js` |
| 102 | `POST` | Main | `axios` | `/api/courses/{t}/lessons` | `createLessonByCourse` | `application/json / json` | `index.pretty.js` |
| 103 | `PUT` | Main | `axios` | `/api/courses/{t}/lessons/{n}` | `updateLessonByCourse` | `application/json / json` | `index.pretty.js` |
| 104 | `GET` | Main | `axios` | `/api/education/cities` | `getEducationsByCities` | `— / json` | `index.pretty.js` |
| 105 | `GET` | Main | `axios` | `/api/education/institutions` | `getEducationInstitutions` | `— / json` | `index.pretty.js` |
| 106 | `GET` | Main | `axios` | `/api/education/regions` | `getEducationsByRegions` | `— / json` | `index.pretty.js` |
| 107 | `GET` | Main | `axios` | `/api/faq/admin/categories` | `getAdminCategories` | `— / json` | `queryKeys-mOUey_m3.js` |
| 108 | `POST` | Main | `axios` | `/api/faq/admin/categories` | `createCategory` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 109 | `POST` | Main | `axios` | `/api/faq/admin/categories/reorder` | `reorderCategories` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 110 | `POST` | Main | `axios` | `/api/faq/admin/categories/{e.categoryId}/subcategories/reorder` | `reorderSubcategories` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 111 | `DELETE` | Main | `axios` | `/api/faq/admin/categories/{e}` | `deleteCategory` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 112 | `PATCH` | Main | `axios` | `/api/faq/admin/categories/{e}` | `updateCategory` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 113 | `GET` | Main | `axios` | `/api/faq/admin/pages` | `getAdminPages` | `— / json` | `queryKeys-mOUey_m3.js` |
| 114 | `POST` | Main | `axios` | `/api/faq/admin/pages` | `createPage` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 115 | `POST` | Main | `axios` | `/api/faq/admin/pages/{a}/inline-media/batch` | `uploadInlineMediaBatch` | `multipart/form-data / json` | `queryKeys-mOUey_m3.js` |
| 116 | `DELETE` | Main | `axios` | `/api/faq/admin/pages/{e.pageId}/inline-media/batch` | `deleteInlineMediaBatch` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 117 | `DELETE` | Main | `axios` | `/api/faq/admin/pages/{e}` | `deletePage` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 118 | `PATCH` | Main | `axios` | `/api/faq/admin/pages/{e}` | `updatePage` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 119 | `GET` | Main | `axios` | `/api/faq/admin/subcategories` | `getAdminSubcategories` | `— / json` | `queryKeys-mOUey_m3.js` |
| 120 | `POST` | Main | `axios` | `/api/faq/admin/subcategories` | `createSubcategory` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 121 | `POST` | Main | `axios` | `/api/faq/admin/subcategories/{e.subcategoryId}/pages/reorder` | `reorderPages` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 122 | `DELETE` | Main | `axios` | `/api/faq/admin/subcategories/{e}` | `deleteSubcategory` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 123 | `PATCH` | Main | `axios` | `/api/faq/admin/subcategories/{e}` | `updateSubcategory` | `application/json / json` | `queryKeys-mOUey_m3.js` |
| 124 | `GET` | Main | `axios` | `/api/faq/categories` | `getCategories` | `— / json` | `queryKeys-mOUey_m3.js` |
| 125 | `GET` | Main | `axios` | `/api/faq/pages` | `getPages` | `— / json` | `queryKeys-mOUey_m3.js` |
| 126 | `GET` | Main | `axios` | `/api/faq/pages/{e}` | `getPage` | `— / json` | `queryKeys-mOUey_m3.js` |
| 127 | `GET` | Main | `axios` | `/api/faq/pages/{pageId}/inline-media/{mediaId}` | `—` | `— / arraybuffer` | `RichTextEditorPreview-t6VVjSTW.js` |
| 128 | `POST` | Main | `axios` | `/api/finance/billing-periods` | `createBillingPeriod` | `application/json / json` | `api-BYU9CjGG.js` |
| 129 | `GET` | Main | `axios` | `/api/finance/billing-periods/{a}` | `getBillingPeriod` | `— / json` | `api-BYU9CjGG.js` |
| 130 | `PATCH` | Main | `axios` | `/api/finance/billing-periods/{a}` | `updateBillingPeriod` | `application/json / json` | `api-BYU9CjGG.js` |
| 131 | `POST` | Main | `axios` | `/api/finance/bonuses` | `addBonus` | `application/json / json` | `api-BYU9CjGG.js` |
| 132 | `PATCH` | Main | `axios` | `/api/finance/bonuses/{a}` | `updateBonus` | `application/json / json` | `api-BYU9CjGG.js` |
| 133 | `POST` | Main | `axios` | `/api/finance/charges` | `addCharge` | `application/json / json` | `api-BYU9CjGG.js` |
| 134 | `PATCH` | Main | `axios` | `/api/finance/charges/{a}` | `updateCharge` | `application/json / json` | `api-BYU9CjGG.js` |
| 135 | `GET` | Main | `axios` | `/api/finance/groups/{a}/summary` | `getGroupSummary` | `— / json` | `api-BYU9CjGG.js` |
| 136 | `GET` | Main | `axios` | `/api/finance/history` | `getFinanceHistory` | `— / json` | `api-BYU9CjGG.js` |
| 137 | `POST` | Main | `axios` | `/api/finance/invoices` | `createInvoice` | `application/json / json` | `api-BYU9CjGG.js` |
| 138 | `PATCH` | Main | `axios` | `/api/finance/invoices/{a}` | `updateInvoice` | `application/json / json` | `api-BYU9CjGG.js` |
| 139 | `GET` | Main | `axios` | `/api/finance/me/summary` | `getFinanceSummary` | `— / json` | `api-BYU9CjGG.js` |
| 140 | `PATCH` | Main | `axios` | `/api/finance/payroll/adjustments/{a}` | `patchPayrollAdjustment` | `application/json / json` | `api-BYU9CjGG.js` |
| 141 | `GET` | Main | `axios` | `/api/finance/payroll/me/periods` | `listMyPayrollPeriods` | `— / json` | `api-BYU9CjGG.js` |
| 142 | `GET` | Main | `axios` | `/api/finance/payroll/me/periods/{a}/lessons` | `listMyPayrollPeriodLessons` | `— / json` | `api-BYU9CjGG.js` |
| 143 | `GET` | Main | `axios` | `/api/finance/payroll/me/statistics` | `getMyPayrollYearStatistics` | `— / json` | `api-BYU9CjGG.js` |
| 144 | `PATCH` | Main | `axios` | `/api/finance/payroll/periods/{a}` | `patchPayrollPeriod` | `application/json / json` | `api-BYU9CjGG.js` |
| 145 | `POST` | Main | `axios` | `/api/finance/payroll/periods/{a}/adjustments` | `createPayrollAdjustment` | `application/json / json` | `api-BYU9CjGG.js` |
| 146 | `GET` | Main | `axios` | `/api/finance/payroll/teachers/{a}/periods` | `listTeacherPayrollPeriods` | `— / json` | `api-BYU9CjGG.js` |
| 147 | `GET` | Main | `axios` | `/api/finance/payroll/teachers/{a}/periods/{e}/lessons` | `listTeacherPayrollPeriodLessons` | `— / json` | `api-BYU9CjGG.js` |
| 148 | `GET` | Main | `axios` | `/api/finance/users/{a}/summary` | `getUserSummary` | `— / json` | `api-BYU9CjGG.js` |
| 149 | `GET` | Main | `axios` | `/api/finance/wallets/users/{a}` | `getUserWallet` | `— / json` | `api-BYU9CjGG.js` |
| 150 | `GET` | Main | `axios` | `/api/goals` | `getAllGoals` | `— / json` | `GoalsTimelineWidget-CtzfJVm7.js` |
| 151 | `POST` | Main | `axios` | `/api/goals/` | `createGoal` | `application/json / json` | `GoalsTimelineWidget-CtzfJVm7.js` |
| 152 | `GET` | Main | `axios` | `/api/goals/olympiads` | `getOlympiads` | `— / json` | `GoalsTimelineWidget-CtzfJVm7.js` |
| 153 | `GET` | Main | `axios` | `/api/goals/olympiads/{s}` | `getOlympiadItem` | `— / json` | `GoalsTimelineWidget-CtzfJVm7.js` |
| 154 | `DELETE` | Main | `axios` | `/api/goals/{s}` | `deleteGoal` | `application/json / json` | `GoalsTimelineWidget-CtzfJVm7.js` |
| 155 | `PUT` | Main | `axios` | `/api/goals/{s}` | `updateGoal` | `application/json / json` | `GoalsTimelineWidget-CtzfJVm7.js` |
| 156 | `GET` | Main | `axios` | `/api/gradebooks/` | `getGradebooks` | `— / json` | `api-CeFnn0Sa.js` |
| 157 | `PATCH` | Main | `axios` | `/api/gradebooks/entries/{s}` | `updateGradebookEntry` | `application/json / json` | `api-CeFnn0Sa.js` |
| 158 | `GET` | Main | `axios` | `/api/gradebooks/groups/{s}/summary` | `getGroupSummary` | `— / json` | `api-CeFnn0Sa.js` |
| 159 | `POST` | Main | `axios` | `/api/gradebooks/individual/sessions/{s}/attendance` | `markIndividualAttendance` | `application/json / json` | `api-CeFnn0Sa.js` |
| 160 | `GET` | Main | `axios` | `/api/gradebooks/individual/sessions/{s}/sheet` | `getIndividualSheet` | `— / json` | `api-CeFnn0Sa.js` |
| 161 | `PATCH` | Main | `axios` | `/api/gradebooks/individual/sessions/{s}/sheet` | `updateIndividualSheet` | `application/json / json` | `api-CeFnn0Sa.js` |
| 162 | `POST` | Main | `axios` | `/api/gradebooks/individual/sessions/{s}/submit` | `submitIndividualSheet` | `application/json / json` | `api-CeFnn0Sa.js` |
| 163 | `GET` | Main | `axios` | `/api/gradebooks/individual/tracks/{s}/history` | `getIndividualTrackHistory` | `— / json` | `api-CeFnn0Sa.js` |
| 164 | `POST` | Main | `axios` | `/api/gradebooks/sessions/{s}/attendance/confirm` | `confirmAttendanceSuggestions` | `application/json / json` | `api-CeFnn0Sa.js` |
| 165 | `PATCH` | Main | `axios` | `/api/gradebooks/sessions/{s}/rows/{e}` | `updateLessonSheetRow` | `application/json / json` | `api-CeFnn0Sa.js` |
| 166 | `GET` | Main | `axios` | `/api/gradebooks/sessions/{s}/sheet` | `getLessonSheet` | `— / json` | `api-CeFnn0Sa.js` |
| 167 | `GET` | Main | `axios` | `/api/gradebooks/statistics` | `getGradebookStatistics` | `— / json` | `api-CeFnn0Sa.js` |
| 168 | `GET` | Main | `axios` | `/api/gradebooks/{s}` | `getGradebook` | `— / json` | `api-CeFnn0Sa.js` |
| 169 | `PATCH` | Main | `axios` | `/api/gradebooks/{s}` | `updateGradebook` | `application/json / json` | `api-CeFnn0Sa.js` |
| 170 | `GET` | Main | `axios` | `/api/groups/` | `getAllGroups` | `— / json` | `index.pretty.js` |
| 171 | `POST` | Main | `axios` | `/api/groups/` | `createGroup` | `application/json / json` | `index.pretty.js` |
| 172 | `GET` | Main | `axios` | `/api/groups/schedule/slots` | `getAllScheduleSlotsByGroup` | `— / json` | `index.pretty.js` |
| 173 | `GET` | Main | `axios` | `/api/groups/sessions` | `getSessions` | `— / json` | `index.pretty.js` |
| 174 | `DELETE` | Main | `axios` | `/api/groups/{e}` | `archiveGroup` | `application/json / json` | `index.pretty.js` |
| 175 | `GET` | Main | `axios` | `/api/groups/{e}` | `getGroupsById` | `— / json` | `index.pretty.js` |
| 176 | `PATCH` | Main | `axios` | `/api/groups/{e}` | `updateGroup` | `application/json / json` | `index.pretty.js` |
| 177 | `GET` | Main | `axios` | `/api/groups/{e}/conference` | `getGroupConference` | `— / json` | `index.pretty.js` |
| 178 | `PATCH` | Main | `axios` | `/api/groups/{e}/conference` | `updateGroupConference` | `application/json / json` | `index.pretty.js` |
| 179 | `GET` | Main | `axios` | `/api/groups/{e}/courses` | `getCoursesByGroupId` | `— / json` | `index.pretty.js` |
| 180 | `DELETE` | Main | `axios` | `/api/groups/{e}/courses/{t}` | `removeCourseByGroup` | `application/json / json` | `index.pretty.js` |
| 181 | `POST` | Main | `axios` | `/api/groups/{e}/courses?generate_course_schedule_for_full_period={n??!1}` | `addCourseByGroup` | `application/json / json` | `index.pretty.js` |
| 182 | `GET` | Main | `axios` | `/api/groups/{e}/info` | `getInfoByGroup` | `— / json` | `index.pretty.js` |
| 183 | `GET` | Main | `axios` | `/api/groups/{e}/lessons` | `getLessonsByGroupId` | `— / json` | `index.pretty.js` |
| 184 | `POST` | Main | `axios` | `/api/groups/{e}/lessons` | `addLessonByGroup` | `application/json / json` | `index.pretty.js` |
| 185 | `DELETE` | Main | `axios` | `/api/groups/{e}/lessons/{t}` | `removeLessonByGroup` | `application/json / json` | `index.pretty.js` |
| 186 | `GET` | Main | `axios` | `/api/groups/{e}/plan` | `getPlanByGroup` | `— / json` | `index.pretty.js` |
| 187 | `POST` | Main | `axios` | `/api/groups/{e}/schedule/slots/generate` | `generateScheduleByGroupId` | `application/json / json` | `index.pretty.js` |
| 188 | `PATCH` | Main | `axios` | `/api/groups/{e}/teacher` | `changeGroupTeacher` | `application/json / json` | `index.pretty.js` |
| 189 | `GET` | Main | `axios` | `/api/groups/{e}/users` | `getUsersByGroupsId` | `— / json` | `index.pretty.js` |
| 190 | `POST` | Main | `axios` | `/api/groups/{e}/users` | `addUsersByGroup` | `application/json / json` | `index.pretty.js` |
| 191 | `DELETE` | Main | `axios` | `/api/groups/{e}/users/{t}` | `removeUsersByGroup` | `application/json / json` | `index.pretty.js` |
| 192 | `GET` | Main | `axios` | `/api/groups/{t}/schedule/slots` | `getScheduleByGroupId, getScheduleSlotsByGroupId` | `— / json` | `index.pretty.js` |
| 193 | `POST` | Main | `axios` | `/api/groups/{t}/schedule/slots` | `createScheduleByGroupId` | `application/json / json` | `index.pretty.js` |
| 194 | `POST` | Main | `axios` | `/api/groups/{t}/schedule/slots/fill` | `fillScheduleSlotsByGroupId` | `application/json / json` | `index.pretty.js` |
| 195 | `POST` | Main | `axios` | `/api/groups/{t}/schedule/slots/save` | `saveScheduleSlotsByGroupId` | `application/json / json` | `index.pretty.js` |
| 196 | `PUT` | Main | `axios` | `/api/groups/{t}/schedule/slots/{n}` | `updateScheduleByGroupIdAndScheduleId` | `application/json / json` | `index.pretty.js` |
| 197 | `PATCH` | Main | `axios` | `/api/groups/{t}/schedule/slots/{n}/status` | `updateScheduleStatusBySlotId` | `application/json / json` | `index.pretty.js` |
| 198 | `PATCH` | Main | `axios` | `/api/groups/{t}/schedule/slots/{n}/teacher` | `updateScheduleTeacherBySlotId` | `application/json / json` | `index.pretty.js` |
| 199 | `GET` | Main | `axios` | `/api/homeworks/` | `getHomeWorks` | `— / json` | `api-BADyuTF2.js` |
| 200 | `GET` | Main | `axios` | `/api/homeworks/statistics` | `getAllHomeWorksStatistics` | `— / json` | `api-BADyuTF2.js` |
| 201 | `GET` | Main | `axios` | `/api/homeworks/{s}/manual-submissions` | `getManualHomeWorkSubmissions` | `— / json` | `api-BADyuTF2.js` |
| 202 | `GET` | Main | `axios` | `/api/homeworks/{s}/submissions` | `getHomeWorkSubmissions` | `— / json` | `api-BADyuTF2.js` |
| 203 | `POST` | Main | `axios` | `/api/homeworks/{s}/submit` | `submitHomeWork` | `multipart/form-data / json` | `api-BADyuTF2.js` |
| 204 | `GET` | Main | `axios` | `/api/individual/` | `getIndividualTracks` | `— / json` | `index.pretty.js` |
| 205 | `POST` | Main | `axios` | `/api/individual/` | `createIndividualTrack` | `application/json / json` | `index.pretty.js` |
| 206 | `GET` | Main | `axios` | `/api/individual/schedule/slots` | `getIndividualSessionsSlots` | `— / json` | `index.pretty.js` |
| 207 | `POST` | Main | `axios` | `/api/individual/sessions` | `createIndividualSessions` | `application/json / json` | `index.pretty.js` |
| 208 | `DELETE` | Main | `axios` | `/api/individual/sessions/{e}` | `deleteIndividualSessionsById` | `application/json / json` | `index.pretty.js` |
| 209 | `PUT` | Main | `axios` | `/api/individual/sessions/{e}` | `updateIndividualSessionsById` | `application/json / json` | `index.pretty.js` |
| 210 | `GET` | Main | `axios` | `/api/individual/templates` | `getIndividualTemplates` | `— / json` | `index.pretty.js` |
| 211 | `POST` | Main | `axios` | `/api/individual/templates` | `createIndividualTemplate` | `application/json / json` | `index.pretty.js` |
| 212 | `DELETE` | Main | `axios` | `/api/individual/templates/{e}` | `deleteIndividualTemplate` | `application/json / json` | `index.pretty.js` |
| 213 | `GET` | Main | `axios` | `/api/individual/templates/{e}` | `getIndividualTemplate` | `— / json` | `index.pretty.js` |
| 214 | `PATCH` | Main | `axios` | `/api/individual/templates/{t}` | `updateIndividualTemplate` | `application/json / json` | `index.pretty.js` |
| 215 | `POST` | Main | `axios` | `/api/individual/templates/{t}/generate` | `generateIndividualTemplateSessions` | `application/json / json` | `index.pretty.js` |
| 216 | `GET` | Main | `axios` | `/api/individual/{e}/schedule/slots/{t}` | `getIndividualScheduleSlotsByIndividualTrackIdAndSlotId` | `— / json` | `index.pretty.js` |
| 217 | `GET` | Main | `axios` | `/api/individual/{t}` | `getIndividualTrackHeader` | `— / json` | `index.pretty.js` |
| 218 | `PATCH` | Main | `axios` | `/api/individual/{t}` | `updateIndividualTrack` | `application/json / json` | `index.pretty.js` |
| 219 | `GET` | Main | `axios` | `/api/individual/{t}/schedule/slots` | `getIndividualScheduleSlotsByIndividualTrackId` | `— / json` | `index.pretty.js` |
| 220 | `POST` | Main | `axios` | `/api/individual/{t}/schedule/slots` | `createIndividualScheduleSlot` | `application/json / json` | `index.pretty.js` |
| 221 | `POST` | Main | `axios` | `/api/individual/{t}/schedule/slots/generate` | `generateIndividualScheduleSlots` | `application/json / json` | `index.pretty.js` |
| 222 | `DELETE` | Main | `axios` | `/api/individual/{t}/schedule/slots/{n}` | `deleteIndividualScheduleSlot` | `application/json / json` | `index.pretty.js` |
| 223 | `PUT` | Main | `axios` | `/api/individual/{t}/schedule/slots/{n}` | `updateIndividualScheduleSlot` | `application/json / json` | `index.pretty.js` |
| 224 | `POST` | Main | `axios` | `/api/individual/{t}/schedule/slots/{n}/generate` | `generateIndividualScheduleSlotSessions` | `application/json / json` | `index.pretty.js` |
| 225 | `PATCH` | Main | `axios` | `/api/individual/{t}/schedule/slots/{n}/status` | `updateIndividualScheduleSlotStatus` | `application/json / json` | `index.pretty.js` |
| 226 | `PATCH` | Main | `axios` | `/api/individual/{t}/schedule/slots/{n}/teacher` | `updateIndividualScheduleSlotTeacher` | `application/json / json` | `index.pretty.js` |
| 227 | `GET` | Main | `axios` | `/api/learning-tracks/{s}/{a}` | `getDetail` | `— / json` | `api-CyerOGKF.js` |
| 228 | `GET` | Main | `axios` | `/api/learning-tracks/{s}/{a}/activity` | `getActivity` | `— / json` | `api-CyerOGKF.js` |
| 229 | `GET` | Main | `axios` | `/api/learning-tracks/{s}/{a}/sessions` | `getSessions` | `— / json` | `api-CyerOGKF.js` |
| 230 | `PATCH` | Main | `axios` | `/api/learning-tracks/{s}/{a}/stage-steps/{t}` | `updateStageStep` | `application/json / json` | `api-CyerOGKF.js` |
| 231 | `GET` | Main | `axios` | `/api/learning-tracks/{s}/{a}/stages` | `getStages` | `— / json` | `api-CyerOGKF.js` |
| 232 | `POST` | Main | `axios` | `/api/learning-tracks/{s}/{a}/stages` | `createStage` | `application/json / json` | `api-CyerOGKF.js` |
| 233 | `PATCH` | Main | `axios` | `/api/learning-tracks/{s}/{a}/stages/{t}` | `updateStage` | `application/json / json` | `api-CyerOGKF.js` |
| 234 | `PATCH` | Main | `axios` | `/api/learning-tracks/{s}/{a}/stages/{t}/archive` | `archiveStage` | `application/json / json` | `api-CyerOGKF.js` |
| 235 | `PUT` | Main | `axios` | `/api/learning-tracks/{s}/{a}/stages/{t}/steps` | `syncStageSteps` | `application/json / json` | `api-CyerOGKF.js` |
| 236 | `GET` | Main | `axios` | `/api/learning-tracks/{s}/{a}/statistics` | `getStatistics` | `— / json` | `api-CyerOGKF.js` |
| 237 | `GET` | Main | `axios` | `/api/learning-tracks/{s}/{a}/statistics/{t}/details` | `getStatisticDetails` | `— / json` | `api-CyerOGKF.js` |
| 238 | `GET` | Main | `axios` | `/api/learning-tracks/{s}/{a}/task-statistics` | `getTaskStatistics` | `— / json` | `api-CyerOGKF.js` |
| 239 | `DELETE` | Main | `axios` | `/api/lesson-copies/{s}/targets/{e}/{t}` | `deleteLessonCopyTarget` | `application/json / json` | `api-B8kgTT3N.js` |
| 240 | `GET` | Main | `axios` | `/api/lesson-credits/me/balance-overview` | `getParentBalanceOverview` | `— / json` | `ParentPaymentsPage-Y5t3Umtn.js` |
| 241 | `GET` | Main | `axios` | `/api/lesson-sessions/{s}` | `getLessonSessionContext` | `— / json` | `api-B8kgTT3N.js` |
| 242 | `GET` | Main | `axios` | `/api/lessons/` | `getAllLessons` | `— / json` | `api-B8kgTT3N.js` |
| 243 | `POST` | Main | `axios` | `/api/lessons/` | `createLessons` | `application/json / json` | `api-B8kgTT3N.js` |
| 244 | `POST` | Main | `axios` | `/api/lessons/blocks/{a}/runs` | `runTaskCode` | `application/json / json` | `CodeEditorExecutableWidget-D4pOZ9X5.js` |
| 245 | `POST` | Main | `axios` | `/api/lessons/blocks/{e}/theory-contents` | `createBlockTheoryContents` | `application/json / json` | `api-B8kgTT3N.js` |
| 246 | `GET` | Main | `axios` | `/api/lessons/blocks/{s}/hint-slides` | `getLessonBlockHintSlides` | `— / json` | `api-B8kgTT3N.js` |
| 247 | `PUT` | Main | `axios` | `/api/lessons/blocks/{s}/hint-slides` | `updateLessonBlockHintSlidesBulk` | `application/json / json` | `api-B8kgTT3N.js` |
| 248 | `GET` | Main | `axios` | `/api/lessons/blocks/{s}/questions` | `getLessonBlockQuestions` | `— / json` | `api-B8kgTT3N.js` |
| 249 | `POST` | Main | `axios` | `/api/lessons/blocks/{s}/questions` | `createLessonBlockQuestions` | `application/json / json` | `api-B8kgTT3N.js` |
| 250 | `PUT` | Main | `axios` | `/api/lessons/blocks/{s}/questions/bulk` | `updateLessonBlockQuestionsBulk` | `application/json / json` | `api-B8kgTT3N.js` |
| 251 | `DELETE` | Main | `axios` | `/api/lessons/blocks/{s}/questions/{e}` | `deleteLessonBlockQuestionsDelete` | `application/json / json` | `api-B8kgTT3N.js` |
| 252 | `DELETE` | Main | `axios` | `/api/lessons/blocks/{s}/theory-contents/{e}` | `deleteBlockTheoryContents` | `application/json / json` | `api-B8kgTT3N.js` |
| 253 | `PUT` | Main | `axios` | `/api/lessons/blocks/{s}/theory-contents/{e}` | `updateBlockTheoryContents` | `application/json / json` | `api-B8kgTT3N.js` |
| 254 | `POST` | Main | `axios` | `/api/lessons/blocks/{s}/theory-contents/{e}/runs` | `runTheoryContent` | `application/json / json` | `api-B8kgTT3N.js` |
| 255 | `POST` | Main | `axios` | `/api/lessons/from-blocks` | `createLessonFromBlocks` | `application/json / json` | `api-B8kgTT3N.js` |
| 256 | `GET` | Main | `axios` | `/api/lessons/{a}/blocks/{_}/attempts/my` | `getMyAttempts` | `— / json` | `CodeEditorExecutableWidget-D4pOZ9X5.js` |
| 257 | `POST` | Main | `axios` | `/api/lessons/{e}/blocks` | `createSlide` | `application/json / json` | `api-B8kgTT3N.js` |
| 258 | `POST` | Main | `axios` | `/api/lessons/{e}/blocks/bulk` | `createLessonTheoryBlocksBulk` | `application/json / json` | `api-B8kgTT3N.js` |
| 259 | `PUT` | Main | `axios` | `/api/lessons/{e}/blocks/{t}` | `updateSlide` | `application/json / json` | `api-B8kgTT3N.js` |
| 260 | `POST` | Main | `axios` | `/api/lessons/{e}/blocks/{t}/hint-media` | `uploadTaskHintMedia` | `multipart/form-data / json` | `api-B8kgTT3N.js` |
| 261 | `POST` | Main | `axios` | `/api/lessons/{e}/inline-media` | `uploadInlineMedia` | `multipart/form-data / json` | `api-B8kgTT3N.js` |
| 262 | `DELETE` | Main | `axios` | `/api/lessons/{e}/inline-media/batch` | `deleteInlineMediaBatch` | `application/json / json` | `api-B8kgTT3N.js` |
| 263 | `POST` | Main | `axios` | `/api/lessons/{e}/inline-media/batch` | `uploadInlineMediaBatch` | `multipart/form-data / json` | `api-B8kgTT3N.js` |
| 264 | `GET` | Main | `axios` | `/api/lessons/{e}/manual-tasks/submissions` | `getManualTaskSubmissions` | `— / json` | `api-B8kgTT3N.js` |
| 265 | `PATCH` | Main | `axios` | `/api/lessons/{e}/manual-tasks/submissions/{t}/review` | `reviewManualTaskSubmission` | `application/json / json` | `api-B8kgTT3N.js` |
| 266 | `POST` | Main | `axios` | `/api/lessons/{e}/manual-tasks/{t}/attachments/presign` | `presignManualTaskAttachment` | `application/json / json` | `api-B8kgTT3N.js` |
| 267 | `POST` | Main | `axios` | `/api/lessons/{e}/manual-tasks/{t}/submissions` | `createManualTaskSubmission` | `application/json / json` | `api-B8kgTT3N.js` |
| 268 | `GET` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/submissions` | `getLessonNotebookSubmissions` | `— / json` | `api-B8kgTT3N.js` |
| 269 | `POST` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/submissions/{t}/executions/retry` | `retryLessonNotebookExecution` | `application/json / json` | `api-B8kgTT3N.js` |
| 270 | `PATCH` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/submissions/{t}/review` | `reviewLessonNotebookSubmission` | `application/json / json` | `api-B8kgTT3N.js` |
| 271 | `GET` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}` | `getLessonNotebookWorkspace` | `— / json` | `api-B8kgTT3N.js` |
| 272 | `POST` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/attachments/presign` | `presignLessonNotebookAttachment` | `application/json / json` | `api-B8kgTT3N.js` |
| 273 | `DELETE` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/grader` | `deleteLessonNotebookGrader` | `application/json / json` | `api-B8kgTT3N.js` |
| 274 | `GET` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/grader` | `getLessonNotebookGrader` | `— / json` | `api-B8kgTT3N.js` |
| 275 | `PUT` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/grader` | `updateLessonNotebookGrader` | `application/json / json` | `api-B8kgTT3N.js` |
| 276 | `POST` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/grader/presign` | `presignLessonNotebookGrader` | `application/json / json` | `api-B8kgTT3N.js` |
| 277 | `PATCH` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/grading` | `updateLessonNotebookGrading` | `application/json / json` | `api-B8kgTT3N.js` |
| 278 | `GET` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/preview-runs` | `getLessonNotebookPreviewExecutions` | `— / json` | `api-B8kgTT3N.js` |
| 279 | `POST` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/preview-runs` | `createLessonNotebookPreviewExecution` | `application/json / json` | `api-B8kgTT3N.js` |
| 280 | `PUT` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/submissions/draft` | `upsertLessonNotebookSubmissionDraft` | `application/json / json` | `api-B8kgTT3N.js` |
| 281 | `POST` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/submit` | `submitLessonNotebook` | `application/json / json` | `api-B8kgTT3N.js` |
| 282 | `PUT` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/template` | `updateLessonNotebookTemplate` | `application/json / json` | `api-B8kgTT3N.js` |
| 283 | `POST` | Main | `axios` | `/api/lessons/{e}/notebook-tasks/{t}/template/presign` | `presignLessonNotebookTemplate` | `application/json / json` | `api-B8kgTT3N.js` |
| 284 | `GET` | Main | `axios` | `/api/lessons/{lessonId}/inline-media/{mediaId}` | `getInlineMediaBlob` | `— / arraybuffer` | `RichTextEditorPreview-t6VVjSTW.js, api-B8kgTT3N.js` |
| 285 | `GET` | Main | `axios` | `/api/lessons/{s}` | `getLessonItem` | `— / json` | `api-B8kgTT3N.js` |
| 286 | `PATCH` | Main | `axios` | `/api/lessons/{s}` | `updateLessonById` | `application/json / json` | `api-B8kgTT3N.js` |
| 287 | `POST` | Main | `axios` | `/api/lessons/{s}/attempts/{e}/submit` | `testSubmit` | `application/json / json` | `api-B8kgTT3N.js` |
| 288 | `POST` | Main | `axios` | `/api/lessons/{s}/attempts/{e}/test/answer` | `testSubmitAnswer, submitTestAnswer` | `application/json / json` | `api-B8kgTT3N.js` |
| 289 | `GET` | Main | `axios` | `/api/lessons/{s}/attempts/{e}/test/state` | `getTestState` | `— / json` | `api-B8kgTT3N.js` |
| 290 | `GET` | Main | `axios` | `/api/lessons/{s}/blocks` | `getLessonBlocks` | `— / json` | `api-B8kgTT3N.js` |
| 291 | `POST` | Main | `axios` | `/api/lessons/{s}/blocks/from-lesson/{e}` | `addLessonBlocksFromLesson` | `application/json / json` | `api-B8kgTT3N.js` |
| 292 | `DELETE` | Main | `axios` | `/api/lessons/{s}/blocks/{e}` | `deleteSlide` | `application/json / json` | `api-B8kgTT3N.js` |
| 293 | `POST` | Main | `axios` | `/api/lessons/{s}/blocks/{e}/hint-slides/view` | `requestTaskHintSlides` | `application/json / json` | `api-B8kgTT3N.js` |
| 294 | `POST` | Main | `axios` | `/api/lessons/{s}/blocks/{e}/test/start` | `testStart` | `application/json / json` | `api-B8kgTT3N.js` |
| 295 | `POST` | Main | `axios` | `/api/lessons/{s}/blocks/{e}/test/start-flow` | `startTest, testSubmitPreview` | `application/json / json` | `api-B8kgTT3N.js` |
| 296 | `POST` | Main | `axios` | `/api/lessons/{s}/blocks/{e}/view` | `markTheoryBlockViewed` | `application/json / json` | `api-B8kgTT3N.js` |
| 297 | `POST` | Main | `axios` | `/api/lessons/{s}/copies` | `createLessonCopy` | `application/json / json` | `api-B8kgTT3N.js` |
| 298 | `GET` | Main | `axios` | `/api/lessons/{s}/materials.zip` | `downloadMaterials` | `— / blob` | `api-B8kgTT3N.js` |
| 299 | `GET` | Main | `axios` | `/api/lessons/{s}/results` | `getLessonResults` | `— / json` | `api-B8kgTT3N.js` |
| 300 | `GET` | Main | `axios` | `/api/lessons/{s}/statistics` | `getLessonStatistics` | `— / json` | `api-B8kgTT3N.js` |
| 301 | `GET` | Main | `axios` | `/api/lessons/{s}/submissions` | `getLessonSubmissions` | `— / json` | `api-B8kgTT3N.js` |
| 302 | `GET` | Main | `axios` | `/api/lessons/{s}/task-statements.zip` | `downloadTaskStatements` | `— / blob` | `api-B8kgTT3N.js` |
| 303 | `GET` | Main | `axios` | `/api/lessons/{s}/tasks` | `getLessonTasks` | `— / json` | `api-B8kgTT3N.js` |
| 304 | `GET` | Main | `axios` | `/api/lessons/{s}/tasks/{e}/submissions` | `getLessonSubmissionsForProblemAllGroup` | `— / json` | `api-B8kgTT3N.js` |
| 305 | `GET` | Billing | `axios` | `/api/payments/bills/{e}` | `getPaymentBill` | `— / json` | `money-S5Br3qkU.js` |
| 306 | `GET` | Billing | `axios` | `/api/payments/my/bills/{e}` | `getMyPaymentBill` | `— / json` | `money-S5Br3qkU.js` |
| 307 | `GET` | Billing | `axios` | `/api/payments/my/table` | `getMyPaymentsTable` | `— / json` | `money-S5Br3qkU.js` |
| 308 | `POST` | Billing | `axios` | `/api/payments/my/wallet/top-up` | `createMyWalletTopUpCheckout` | `application/json / json` | `money-S5Br3qkU.js` |
| 309 | `POST` | Billing | `axios` | `/api/payments/my/{e}/checkout` | `createMyPaymentCheckout` | `application/json / json` | `money-S5Br3qkU.js` |
| 310 | `POST` | Billing | `axios` | `/api/payments/platform/bills` | `createPaymentBill` | `application/json / json` | `money-S5Br3qkU.js` |
| 311 | `GET` | Billing | `axios` | `/api/payments/platform/scopes/{e.scopeType}/{e.scopeId}/preview` | `getPaymentScopePreview` | `— / json` | `money-S5Br3qkU.js` |
| 312 | `GET` | Billing | `axios` | `/api/payments/table` | `getPaymentsTable` | `— / json` | `money-S5Br3qkU.js` |
| 313 | `GET` | Billing | `axios` | `/api/payments/turnover` | `getTurnover` | `— / json` | `money-S5Br3qkU.js` |
| 314 | `GET` | Main | `axios` | `/api/problem-editor/jobs/{encodeURIComponent(t)}` | `getJob` | `— / json` | `platformRepository-BuEQZH4E.js` |
| 315 | `POST` | Main | `axios` | `/api/problem-editor/jobs/{encodeURIComponent(t)}/cancel` | `cancelJob` | `application/json / json` | `platformRepository-BuEQZH4E.js` |
| 316 | `GET` | Main | `axios` | `/api/problem-editor/problems` | `catalog` | `— / json` | `platformRepository-BuEQZH4E.js` |
| 317 | `POST` | Main | `axios` | `/api/problem-editor/problems` | `create` | `application/json / json` | `platformRepository-BuEQZH4E.js` |
| 318 | `POST` | Main | `axios` | `/api/problem-editor/problems/open` | `openFromLesson` | `application/json / json` | `platformRepository-BuEQZH4E.js` |
| 319 | `GET` | Main | `axios` | `/api/problem-editor/problems/{n.problemId}/versions/{n.contentRevision}` | `getVersion, getJob` | `— / json` | `platformRepository-BuEQZH4E.js` |
| 320 | `GET` | Main | `axios` | `/api/problem-editor/problems/{t}` | `get` | `— / json` | `platformRepository-BuEQZH4E.js` |
| 321 | `PUT` | Main | `axios` | `/api/problem-editor/problems/{t}/draft` | `save` | `application/json / json` | `platformRepository-BuEQZH4E.js` |
| 322 | `POST` | Main | `axios` | `/api/problem-editor/problems/{t}/import-execution` | `importExecution` | `application/json / json` | `platformRepository-BuEQZH4E.js` |
| 323 | `GET` | Main | `axios` | `/api/problem-editor/problems/{t}/jobs` | `jobs` | `— / json` | `platformRepository-BuEQZH4E.js` |
| 324 | `POST` | Main | `axios` | `/api/problem-editor/problems/{t}/jobs` | `startJob` | `application/json / json` | `platformRepository-BuEQZH4E.js` |
| 325 | `GET` | Main | `axios` | `/api/problem-editor/publications/{e}/attachments/{t}` | `downloadPublishedAttachment` | `— / blob` | `api--Vaw5NEQ.js` |
| 326 | `POST` | Main | `axios` | `/api/problem-editor/sources/{e.sourceProblemId}/draft` | `save` | `application/json / json` | `useEditorSource-BbO5FPld.js` |
| 327 | `GET` | Main | `axios` | `/api/problem-editor/sources/{e}` | `get` | `— / json` | `useEditorSource-BbO5FPld.js` |
| 328 | `GET` | Main | `axios` | `/api/problems` | `catalog, getAllProblems` | `— / json` | `api--Vaw5NEQ.js` |
| 329 | `DELETE` | Main | `axios` | `/api/problems/examples/{e}` | `deleteProblemExamplesById` | `application/json / json` | `api--Vaw5NEQ.js` |
| 330 | `PUT` | Main | `axios` | `/api/problems/examples/{t}` | `updateProblemExamplesId` | `application/json / json` | `api--Vaw5NEQ.js` |
| 331 | `GET` | Main | `axios` | `/api/problems/{e}` | `getProblemById, getTaskItem` | `— / json` | `api--Vaw5NEQ.js, api-YS3-Qi_s.js` |
| 332 | `GET` | Main | `axios` | `/api/problems/{e}/statement.pdf` | `downloadStatementPdf` | `— / blob` | `api--Vaw5NEQ.js` |
| 333 | `GET` | Main | `axios` | `/api/problems/{problemId}/statement-media/{mediaId}` | `—` | `— / arraybuffer` | `RichTextEditorPreview-t6VVjSTW.js` |
| 334 | `POST` | Main | `axios` | `/api/problems/{t}/examples` | `addProblemExamplesId` | `application/json / json` | `api--Vaw5NEQ.js` |
| 335 | `PUT` | Main | `axios` | `/api/problems/{t}/extra` | `updateContestExtra` | `application/json / json` | `api--Vaw5NEQ.js` |
| 336 | `DELETE` | Main | `axios` | `/api/problems/{t}/statement-media/batch` | `deleteStatementMediaBatch` | `application/json / json` | `api--Vaw5NEQ.js` |
| 337 | `POST` | Main | `axios` | `/api/problems/{t}/statement-media/batch` | `uploadStatementMediaBatch` | `multipart/form-data / json` | `api--Vaw5NEQ.js` |
| 338 | `GET` | Main | `axios` | `/api/programming-languages/` | `getLanguages` | `— / json` | `LessonsMethodologistPreview-DynfFFpf.js` |
| 339 | `GET` | Main | `axios` | `/api/reports/` | `getAllReports` | `— / json` | `index.pretty.js` |
| 340 | `POST` | Main | `axios` | `/api/reports/` | `createReport` | `application/json / json` | `index.pretty.js` |
| 341 | `GET` | Main | `axios` | `/api/reports/{e}` | `getReport` | `— / json` | `index.pretty.js` |
| 342 | `PATCH` | Main | `axios` | `/api/reports/{e}` | `updateReport` | `application/json / json` | `index.pretty.js` |
| 343 | `GET` | Main | `axios` | `/api/schedule/plan` | `getSchedulePlan` | `— / json` | `api-yIvPSx4a.js` |
| 344 | `POST` | Main | `axios` | `/api/schedule/plan/courses` | `addSchedulePlanCourses` | `application/json / json` | `api-yIvPSx4a.js` |
| 345 | `DELETE` | Main | `axios` | `/api/schedule/plan/courses/{s}` | `removeSchedulePlanCourse` | `application/json / json` | `api-yIvPSx4a.js` |
| 346 | `POST` | Main | `axios` | `/api/schedule/plan/lessons` | `addSchedulePlanLessons` | `application/json / json` | `api-yIvPSx4a.js` |
| 347 | `PUT` | Main | `axios` | `/api/schedule/plan/lessons/order` | `updateSchedulePlanLessonOrder` | `application/json / json` | `api-yIvPSx4a.js` |
| 348 | `DELETE` | Main | `axios` | `/api/schedule/plan/lessons/{s}` | `removeSchedulePlanLesson` | `application/json / json` | `api-yIvPSx4a.js` |
| 349 | `POST` | Main | `axios` | `/api/schedule/recurrence/change` | `changeScheduleRecurrence` | `application/json / json` | `api-yIvPSx4a.js` |
| 350 | `PATCH` | Main | `axios` | `/api/schedule/sessions/{s}` | `updateStandaloneSession` | `application/json / json` | `api-yIvPSx4a.js` |
| 351 | `GET` | Main | `axios` | `/api/schedule/slots` | `getScheduleSlots` | `— / json` | `api-yIvPSx4a.js` |
| 352 | `POST` | Main | `axios` | `/api/schedule/slots/assignments/clear` | `clearScheduleSlotAssignments` | `application/json / json` | `api-yIvPSx4a.js` |
| 353 | `POST` | Main | `axios` | `/api/schedule/slots/fill` | `fillScheduleSlots` | `application/json / json` | `api-yIvPSx4a.js` |
| 354 | `POST` | Main | `axios` | `/api/schedule/slots/generate` | `generateScheduleSlots` | `application/json / json` | `api-yIvPSx4a.js` |
| 355 | `POST` | Main | `axios` | `/api/schedule/slots/save` | `saveScheduleSlots` | `application/json / json` | `api-yIvPSx4a.js` |
| 356 | `PATCH` | Main | `axios` | `/api/schedule/slots/{e.slotId}/early-access` | `updateScheduleSlotEarlyAccess` | `application/json / json` | `api-yIvPSx4a.js` |
| 357 | `PATCH` | Main | `axios` | `/api/schedule/slots/{n}/teacher` | `updateScheduleSlotTeacher` | `application/json / json` | `api-yIvPSx4a.js` |
| 358 | `PUT` | Main | `axios` | `/api/schedule/slots/{s.id}` | `updateScheduleSlotTime` | `application/json / json` | `api-yIvPSx4a.js` |
| 359 | `DELETE` | Main | `axios` | `/api/schedule/slots/{s}` | `deleteScheduleSlot` | `application/json / json` | `api-yIvPSx4a.js` |
| 360 | `PATCH` | Main | `axios` | `/api/schedule/slots/{s}/reschedule` | `rescheduleSlotWithTeacher` | `application/json / json` | `api-yIvPSx4a.js` |
| 361 | `GET` | Main | `axios` | `/api/subjects/` | `getAllSubjects` | `— / json` | `index.pretty.js` |
| 362 | `POST` | Main | `axios` | `/api/subjects/` | `createSubjects` | `application/json / json` | `index.pretty.js` |
| 363 | `DELETE` | Main | `axios` | `/api/subjects/{e}` | `deleteSubjects` | `application/json / json` | `index.pretty.js` |
| 364 | `PUT` | Main | `axios` | `/api/subjects/{t}` | `updateSubjects` | `application/json / json` | `index.pretty.js` |
| 365 | `POST` | Main | `axios` | `/api/users` | `createUser` | `application/json / json` | `index.pretty.js` |
| 366 | `GET` | Main | `axios` | `/api/users/` | `getAllUsers` | `— / json` | `index.pretty.js` |
| 367 | `GET` | Main | `axios` | `/api/users/absences/all` | `list` | `— / json` | `EditAbsenceFeature-DGapMZlk.js` |
| 368 | `GET` | Main | `axios` | `/api/users/absences/calendar` | `calendar` | `— / json` | `EditAbsenceFeature-DGapMZlk.js` |
| 369 | `POST` | Main | `axios` | `/api/users/bulk` | `createUsersBulk` | `application/json / json` | `index.pretty.js` |
| 370 | `GET` | Main | `axios` | `/api/users/lookup-by-email` | `lookupUserByEmail` | `— / json` | `index.pretty.js` |
| 371 | `GET` | Main | `axios` | `/api/users/manager-dashboard/new-students` | `getNewStudents` | `— / json` | `index.pretty.js` |
| 372 | `GET` | Main | `axios` | `/api/users/manager-dashboard/teacher-debts` | `getTeacherDebts` | `— / json` | `index.pretty.js` |
| 373 | `GET` | Main | `axios` | `/api/users/me` | `getMe, getSessionUser` | `— / json` | `index.pretty.js` |
| 374 | `PATCH` | Main | `axios` | `/api/users/me` | `updateProfilePatch` | `application/json / json` | `index.pretty.js` |
| 375 | `PUT` | Main | `axios` | `/api/users/me` | `updateProfile` | `application/json / json` | `index.pretty.js` |
| 376 | `GET` | Main | `axios` | `/api/users/me/children` | `getMyChildren` | `— / json` | `index.pretty.js` |
| 377 | `POST` | Main | `axios` | `/api/users/me/password` | `updatePassword` | `application/json / json` | `index.pretty.js` |
| 378 | `POST` | Main | `axios` | `/api/users/register` | `register` | `application/json / json` | `index.pretty.js` |
| 379 | `POST` | Main | `axios` | `/api/users/register/confirm` | `registerConfirm` | `application/json / json` | `index.pretty.js` |
| 380 | `POST` | Main | `axios` | `/api/users/register/resend` | `resendConfirmRegistration` | `application/json / json` | `index.pretty.js` |
| 381 | `GET` | Main | `axios` | `/api/users/statistics` | `getStatistics` | `— / json` | `index.pretty.js` |
| 382 | `GET` | Main | `axios` | `/api/users/{e}` | `getUserById` | `— / json` | `index.pretty.js` |
| 383 | `PATCH` | Main | `axios` | `/api/users/{e}` | `updateUserByIdPatch` | `application/json / json` | `index.pretty.js` |
| 384 | `PUT` | Main | `axios` | `/api/users/{e}` | `updateUserById` | `application/json / json` | `index.pretty.js` |
| 385 | `GET` | Main | `axios` | `/api/users/{e}/absences` | `listUserAbsences, own` | `— / json` | `index.pretty.js, EditAbsenceFeature-DGapMZlk.js` |
| 386 | `POST` | Main | `axios` | `/api/users/{e}/absences` | `createUserAbsence, save` | `application/json / json` | `index.pretty.js, EditAbsenceFeature-DGapMZlk.js` |
| 387 | `DELETE` | Main | `axios` | `/api/users/{e}/absences/{t}` | `cancel` | `application/json / json` | `EditAbsenceFeature-DGapMZlk.js` |
| 388 | `GET` | Main | `axios` | `/api/users/{e}/absences/{t}` | `get` | `— / json` | `EditAbsenceFeature-DGapMZlk.js` |
| 389 | `PUT` | Main | `axios` | `/api/users/{e}/absences/{t}` | `save` | `application/json / json` | `EditAbsenceFeature-DGapMZlk.js` |
| 390 | `PATCH` | Main | `axios` | `/api/users/{e}/absences/{t}/status` | `decide` | `application/json / json` | `EditAbsenceFeature-DGapMZlk.js` |
| 391 | `DELETE` | Main | `axios` | `/api/users/{e}/avatar` | `deleteAvatarByUserId` | `application/json / json` | `index.pretty.js` |
| 392 | `POST` | Main | `axios` | `/api/users/{e}/avatar` | `updateAvatarByUserId` | `multipart/form-data / json` | `index.pretty.js` |
| 393 | `PUT` | Main | `axios` | `/api/users/{e}/children` | `replaceParentChildren` | `application/json / json` | `index.pretty.js` |
| 394 | `GET` | Main | `axios` | `/api/users/{e}/debts` | `getDebts` | `— / json` | `index.pretty.js` |
| 395 | `GET` | Main | `axios` | `/api/users/{e}/debts/items` | `listTeacherDebts` | `— / json` | `index.pretty.js` |
| 396 | `GET` | Main | `axios` | `/api/users/{e}/educations` | `getUserEducations` | `— / json` | `index.pretty.js` |
| 397 | `POST` | Main | `axios` | `/api/users/{e}/educations` | `createEducation` | `application/json / json` | `index.pretty.js` |
| 398 | `DELETE` | Main | `axios` | `/api/users/{e}/educations/{t}` | `deleteEducation` | `application/json / json` | `index.pretty.js` |
| 399 | `PUT` | Main | `axios` | `/api/users/{e}/educations/{t}` | `updateEducation` | `application/json / json` | `index.pretty.js` |
| 400 | `GET` | Main | `axios` | `/api/users/{e}/groups` | `getUserGroups` | `— / json` | `index.pretty.js` |
| 401 | `GET` | Main | `axios` | `/api/users/{e}/preview` | `getUserPreview` | `— / json` | `index.pretty.js` |
| 402 | `PUT` | Main | `axios` | `/api/users/{e}/roles` | `replaceRoles` | `application/json / json` | `index.pretty.js` |
| 403 | `GET` | Main | `axios` | `/api/users/{e}/subject-experiences` | `getSubjectExperiences` | `— / json` | `index.pretty.js` |
| 404 | `POST` | Main | `axios` | `/api/users/{e}/subject-experiences` | `createSubjectExperience` | `application/json / json` | `index.pretty.js` |
| 405 | `DELETE` | Main | `axios` | `/api/users/{e}/subject-experiences/{t}` | `deleteSubjectExperience` | `application/json / json` | `index.pretty.js` |
| 406 | `PATCH` | Main | `axios` | `/api/users/{e}/subject-experiences/{t}` | `updateSubjectExperience` | `application/json / json` | `index.pretty.js` |
| 407 | `GET` | Main | `axios` | `/api/users/{e}/task-analytics` | `getStudentTaskAnalytics` | `— / json` | `index.pretty.js` |
| 408 | `GET` | Main | `axios` | `/api/users/{n}/events/calendar` | `getEventsCalendarByUserId` | `— / json` | `index.pretty.js` |
| 409 | `GET` | Main | `axios` | `/api/users/{s}/calendar` | `getLessonsCalendar, getUserSchedule` | `— / json` | `api-B8kgTT3N.js, api-yIvPSx4a.js` |
| 410 | `GET` | Main | `axios` | `/api/users/{s}/learning-tracks/overview` | `getOverview` | `— / json` | `api-CyerOGKF.js` |
| 411 | `GET` | Main | `axios` | `/api/users/{s}/lessons` | `getUserLessons` | `— / json` | `api-B8kgTT3N.js` |
| 412 | `GET` | Main | `axios` | `/api/users/{t}/recommendations` | `getRecommendations` | `— / json` | `StudentProfilePage-GGOhRxAO.js` |
| 413 | `POST` | Main | `axios` | `/api/users/{t}/recommendations` | `createRecommendation` | `application/json / json` | `StudentProfilePage-GGOhRxAO.js` |
| 414 | `DELETE` | Main | `axios` | `/api/users/{t}/recommendations/{s}` | `deleteRecommendation` | `application/json / json` | `StudentProfilePage-GGOhRxAO.js` |
| 415 | `PATCH` | Main | `axios` | `/api/users/{t}/recommendations/{s}` | `updateRecommendation` | `application/json / json` | `StudentProfilePage-GGOhRxAO.js` |
| 416 | `PATCH` | Main | `axios` | `/api/users/{t}/recommendations/{s}/status` | `updateRecommendationStatus` | `application/json / json` | `StudentProfilePage-GGOhRxAO.js` |
| 417 | `GET` | Notifications | `axios` | `/notifications-api/notifications` | `getList` | `— / json` | `index.pretty.js` |
| 418 | `POST` | Notifications | `axios` | `/notifications-api/notifications/read_all` | `markAllAsRead` | `application/json / json` | `index.pretty.js` |
| 419 | `GET` | Notifications | `fetch-sse` | `/notifications-api/notifications/stream` | `sie (notifications SSE)` | `— / text/event-stream` | `index.pretty.js` |
| 420 | `GET` | Notifications | `axios` | `/notifications-api/notifications/unread_count` | `getUnreadCount` | `— / json` | `index.pretty.js` |
| 421 | `POST` | Notifications | `axios` | `/notifications-api/notifications/{e}/read` | `markAsRead` | `application/json / json` | `index.pretty.js` |
| 422 | `POST` | External S3 | `fetch-presigned` | `<presigned.url>` | `p (presigned multipart upload)` | `multipart/form-data / empty` | `api-B8kgTT3N.js` |
| 423 | `WS` | Realtime WS | `websocket` | `wss://youit-edu.ru/connection/websocket` | `qse (Centrifugo v5 JSON)` | `application/json / json` | `index.pretty.js` |

---
## 5. Протоколы прогонов краулинга (42 файлов в `artifacts/crawl/pages/`)

| Файл прогона | Маршрут | Итоговый URL | Вызовов | Кликов | Скриншот |
|---|---|---|---|---|---|
| `camps.json` | `/camps` | `https://youit-edu.ru/camps` | 9 | 4 | `artifacts/crawl/shots/camps.png` |
| `chat_widget.json` | `/__chat__` | `https://youit-edu.ru/?profile_tab=personal` | 26 | 0 | — |
| `confirm_registration.json` | `/confirm-registration` | `https://youit-edu.ru/confirm-registration` | 2 | 0 | `artifacts/crawl/shots/confirm_registration.png` |
| `course_enrollments.json` | `/course-enrollments` | `https://youit-edu.ru/course-enrollments` | 9 | 4 | `artifacts/crawl/shots/course_enrollments.png` |
| `courses.json` | `/courses` | `https://youit-edu.ru/courses` | 10 | 3 | `artifacts/crawl/shots/courses.png` |
| `courses_interactive.json` | `/courses` | `https://youit-edu.ru/courses` | 8 | 1 | `artifacts/crawl/shots/courses_interactive.png` |
| `faq.json` | `/faq` | `https://youit-edu.ru/faq` | 10 | 2 | `artifacts/crawl/shots/faq.png` |
| `faq_page_1.json` | `/faq/pages/1` | `https://youit-edu.ru/faq/pages/1` | 8 | 1 | `artifacts/crawl/shots/faq_page_1.png` |
| `finances.json` | `/finances` | `https://youit-edu.ru/finances` | 9 | 4 | `artifacts/crawl/shots/finances.png` |
| `forgot_password.json` | `/forgot-password` | `https://youit-edu.ru/forgot-password` | 2 | 0 | `artifacts/crawl/shots/forgot_password.png` |
| `goals.json` | `/goals` | `https://youit-edu.ru/goals?goal_source=student` | 12 | 6 | `artifacts/crawl/shots/goals.png` |
| `goals_interactive.json` | `/goals?goal_source=student` | `https://youit-edu.ru/goals?goal_source=teacher` | 10 | 1 | `artifacts/crawl/shots/goals_interactive.png` |
| `groups.json` | `/groups` | `https://youit-edu.ru/groups` | 9 | 4 | `artifacts/crawl/shots/groups.png` |
| `homeworks.json` | `/homeworks` | `https://youit-edu.ru/homeworks?homeworks_tab=active` | 13 | 4 | `artifacts/crawl/shots/homeworks.png` |
| `homeworks_interactive.json` | `/homeworks?homeworks_tab=active` | `https://youit-edu.ru/homeworks?homeworks_tab=active` | 12 | 1 | `artifacts/crawl/shots/homeworks_interactive.png` |
| `individual.json` | `/individual` | `https://youit-edu.ru/individual` | 9 | 4 | `artifacts/crawl/shots/individual.png` |
| `lesson_session_768_interactive.json` | `/lesson-sessions/768` | `https://youit-edu.ru/lesson-sessions/768?lesson_blocks_tab=homework&lesson_tab=tasks&lesson_tasks_tab=tasks&lesson_results_tab=tasks&sendings_tab=code&lesson_statistics_tab=lesson` | 19 | 1 | `artifacts/crawl/shots/lesson_session_768_interactive.png` |
| `lesson_sessions_768.json` | `/lesson-sessions/768` | `https://youit-edu.ru/lesson-sessions/768?lesson_blocks_tab=lesson&lesson_tab=main` | 14 | 2 | `artifacts/crawl/shots/lesson_sessions_768.png` |
| `lesson_sessions_899.json` | `/lesson-sessions/899` | `https://youit-edu.ru/lesson-sessions/899?lesson_blocks_tab=lesson&lesson_tab=main` | 14 | 39 | `artifacts/crawl/shots/lesson_sessions_899.png` |
| `lessons.json` | `/lessons` | `https://youit-edu.ru/lessons?lessons_tab=active` | 13 | 3 | `artifacts/crawl/shots/lessons.png` |
| `lessons_1480.json` | `/lessons/1480` | `https://youit-edu.ru/lesson-sessions/899?lesson_blocks_tab=lesson&lesson_tab=main` | 12 | 1 | `artifacts/crawl/shots/lessons_1480.png` |
| `lessons_906.json` | `/lessons/906` | `https://youit-edu.ru/?profile_tab=personal` | 12 | 1 | `artifacts/crawl/shots/lessons_906.png` |
| `lessons_931.json` | `/lessons/931` | `https://youit-edu.ru/lesson-sessions/768?lesson_blocks_tab=lesson&lesson_tab=main` | 12 | 1 | `artifacts/crawl/shots/lessons_931.png` |
| `lessons_groups.json` | `/lessons/groups` | `https://youit-edu.ru/lessons/groups?lesson_blocks_tab=lesson` | 9 | 2 | `artifacts/crawl/shots/lessons_groups.png` |
| `login.json` | `/login` | `https://youit-edu.ru/login` | 2 | 0 | `artifacts/crawl/shots/login.png` |
| `my_students.json` | `/my-students` | `https://youit-edu.ru/my-students` | 9 | 4 | `artifacts/crawl/shots/my_students.png` |
| `notifications.json` | `/notifications` | `https://youit-edu.ru/homeworks?homeworks_tab=active` | 11 | 2 | `artifacts/crawl/shots/notifications.png` |
| `notifications_interactive.json` | `/` | `https://youit-edu.ru/?profile_tab=personal` | 7 | 1 | `artifacts/crawl/shots/notifications_interactive.png` |
| `payments.json` | `/payments` | `https://youit-edu.ru/payments` | 9 | 4 | `artifacts/crawl/shots/payments.png` |
| `problem_editor.json` | `/problem-editor` | `https://youit-edu.ru/problem-editor` | 9 | 4 | `artifacts/crawl/shots/problem_editor.png` |
| `profile.json` | `/profile` | `https://youit-edu.ru/profile` | 10 | 18 | `artifacts/crawl/shots/profile.png` |
| `profile_interactive.json` | `/?profile_tab=personal` | `https://youit-edu.ru/?profile_tab=personal` | 9 | 1 | `artifacts/crawl/shots/profile_interactive.png` |
| `register.json` | `/register` | `https://youit-edu.ru/register` | 2 | 0 | `artifacts/crawl/shots/register.png` |
| `reports.json` | `/reports` | `https://youit-edu.ru/reports?view_reports_tab=actual` | 10 | 4 | `artifacts/crawl/shots/reports.png` |
| `root.json` | `/` | `https://youit-edu.ru/?profile_tab=personal` | 9 | 8 | `artifacts/crawl/shots/root.png` |
| `schedule.json` | `/schedule` | `https://youit-edu.ru/?profile_tab=personal` | 11 | 2 | `artifacts/crawl/shots/schedule.png` |
| `schedule_interactive.json` | `/schedule` | `https://youit-edu.ru/schedule?schedule_lesson_type=all` | 9 | 1 | `artifacts/crawl/shots/schedule_interactive.png` |
| `students_103_learning_tracks_group_76.json` | `/students/103/learning-tracks/group/76` | `https://youit-edu.ru/lesson-sessions/768?lesson_blocks_tab=lesson&lesson_tab=main` | 10 | 3 | `artifacts/crawl/shots/students_103_learning_tracks_group_76.png` |
| `submissions_queue.json` | `/submissions/queue` | `https://youit-edu.ru/submissions/queue` | 9 | 4 | `artifacts/crawl/shots/submissions_queue.png` |
| `users_student.json` | `/users/student` | `https://youit-edu.ru/users/student` | 9 | 4 | `artifacts/crawl/shots/users_student.png` |
| `users_teacher.json` | `/users/teacher` | `https://youit-edu.ru/users/teacher` | 9 | 4 | `artifacts/crawl/shots/users_teacher.png` |
| `vacations.json` | `/vacations` | `https://youit-edu.ru/vacations` | 9 | 4 | `artifacts/crawl/shots/vacations.png` |
