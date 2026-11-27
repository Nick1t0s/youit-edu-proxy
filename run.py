#!/usr/bin/env python3
"""Запуск локального HTTP-сервера прокси youit-edu.ru."""

from __future__ import annotations

import logging
import os

import uvicorn


def main() -> None:
    """Запускает uvicorn с приложением app.main:app."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s: %(message)s")
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("app.main:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
