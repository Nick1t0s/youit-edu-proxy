"""Pydantic-модели для валидации входных данных и структур сессии."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class LoginFormInput(BaseModel):
    """Параметры формы входа пользователя."""

    username: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=512)
    remember_me: bool = True

    @field_validator("username")
    @classmethod
    def _strip_username(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Email обязателен")
        return cleaned


class ConfirmCodeInput(BaseModel):
    """Параметры подтверждения входа или регистрации по 6-значному коду."""

    challenge_id: str = Field(min_length=1, max_length=256)
    code: str = Field(min_length=6, max_length=12)

    @field_validator("code")
    @classmethod
    def _clean_code(cls, value: str) -> str:
        digits = "".join(ch for ch in value if ch.isdigit())
        if len(digits) != 6:
            raise ValueError("Код должен содержать 6 цифр")
        return digits


class PasswordResetRequestInput(BaseModel):
    """Запрос кода восстановления пароля по email."""

    email: str = Field(min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def _strip_email(cls, value: str) -> str:
        cleaned = value.strip()
        if "@" not in cleaned:
            raise ValueError("Некорректный email")
        return cleaned


class PasswordResetConfirmInput(BaseModel):
    """Подтверждение сброса пароля кодом."""

    email: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=6, max_length=12)
    new_password: str = Field(min_length=8, max_length=512)
    confirm_password: str = Field(min_length=1, max_length=512)

    @field_validator("email")
    @classmethod
    def _strip_email(cls, value: str) -> str:
        return value.strip()

    @field_validator("code")
    @classmethod
    def _clean_code(cls, value: str) -> str:
        digits = "".join(ch for ch in value if ch.isdigit())
        if len(digits) != 6:
            raise ValueError("Код должен содержать 6 цифр")
        return digits

    def model_post_init(self, __context: object) -> None:
        """Проверяет совпадение паролей и базовую сложность."""
        if self.new_password != self.confirm_password:
            raise ValueError("Пароли не совпадают")
        if not any(ch.isalpha() for ch in self.new_password):
            raise ValueError("Пароль должен содержать букву")
        if not any(ch.isdigit() for ch in self.new_password):
            raise ValueError("Пароль должен содержать цифру")


class SubmitSolutionInput(BaseModel):
    """Параметры отправки решения задачи."""

    langid: Literal["cpp", "python3"] = "cpp"
    code_text: str = Field(default="", max_length=500_000)


class ProxySession(BaseModel):
    """Сохранённая серверная сессия пользователя с upstream cookies."""

    proxy_sid: str
    user_id: int
    active_role: str = "student"
    roles: list[str] = Field(default_factory=lambda: ["student"])
    user: dict = Field(default_factory=dict)
    cookies: dict[str, str] = Field(default_factory=dict)
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class PendingSubmission:
    """Посылка, за которой прокси следит до итогового вердикта."""

    user_id: int
    session_id: int
    contest_id: int
    submission_id: str

    @property
    def key(self) -> tuple[int, int, str]:
        """Возвращает уникальный ключ опроса и записи кеша."""
        return self.user_id, self.contest_id, self.submission_id
