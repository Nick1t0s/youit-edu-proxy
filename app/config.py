"""Конфигурация приложения и пути хранения кеша."""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
DATA_DIR = Path(os.environ.get("YOUIT_PROXY_DATA_DIR", str(PROJECT_DIR / "data")))
DB_PATH = Path(os.environ.get("YOUIT_PROXY_DB_PATH", str(DATA_DIR / "proxy_cache.db")))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

YOUIT_BASE_URL = os.environ.get("YOUIT_BASE_URL", "https://youit-edu.ru").rstrip("/")
SESSION_COOKIE_NAME = os.environ.get("YOUIT_PROXY_COOKIE_NAME", "youit_proxy_sid")
DEFAULT_TIMEZONE = os.environ.get("YOUIT_PROXY_TIMEZONE", "Europe/Moscow")
REQUEST_TIMEOUT_SECONDS = float(os.environ.get("YOUIT_PROXY_TIMEOUT", "30.0"))
SYNC_REQUEST_TIMEOUT_SECONDS = float(os.environ.get("YOUIT_PROXY_SYNC_TIMEOUT", "15.0"))
SYNC_CONCURRENCY = int(os.environ.get("YOUIT_PROXY_SYNC_CONCURRENCY", "8"))
ALLOWED_LANGUAGES = (
    ("cpp", "GNU C++ (cpp)"),
    ("python3", "Python 3 (python3)"),
)
ALLOWED_EXTENSIONS = {".py", ".cpp", ".cc", ".cxx", ".hpp", ".h", ".txt"}
