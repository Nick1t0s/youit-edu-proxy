"""Точка входа FastAPI-приложения прокси youit-edu.ru."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import httpx

from app.config import BASE_DIR, DATABASE_URL, DB_PATH, YOUIT_BASE_URL
from app.cache_schedule import CacheScheduler
from app.db import ProxyDatabase
from app.routes_auth import router as auth_router
from app.routes_profile import router as profile_router
from app.routes_proxy import _NotAuthenticated, router as proxy_router
from app.submission_polling import SubmissionPoller
from app.sync_service import SyncManager
from app.upstream import UpstreamAuthError, UpstreamClient


def create_app(
    *,
    database_url: str | None = None,
    db_path: Path | None = None,
    base_url: str = YOUIT_BASE_URL,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Создаёт и настраивает экземпляр FastAPI со всеми маршрутами и шаблонами."""
    if db_path is not None:
        db = ProxyDatabase(db_path=db_path)
    else:
        db = ProxyDatabase(dsn=database_url or DATABASE_URL or None, db_path=DB_PATH)
    upstream = UpstreamClient(db, base_url=base_url, http_transport=http_transport)
    sync_manager = SyncManager(db, upstream)
    scheduler = CacheScheduler(db, sync_manager)
    submission_poller = SubmissionPoller(db, upstream)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            scheduler.start()
            submission_poller.resume()
            yield
        finally:
            await submission_poller.aclose()
            await scheduler.stop()
            await sync_manager.aclose()
            await upstream.aclose()
            db.close()

    application = FastAPI(title="YouIT Codeforces Proxy", docs_url=None, redoc_url=None, lifespan=_lifespan)
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

    application.state.db = db
    application.state.upstream = upstream
    application.state.sync_manager = sync_manager
    application.state.scheduler = scheduler
    application.state.submission_poller = submission_poller
    application.state.templates = templates

    application.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    @application.exception_handler(_NotAuthenticated)
    async def _handle_not_authenticated(request: Request, exc: _NotAuthenticated) -> RedirectResponse:
        target = quote(exc.next_url or "/groups")
        return RedirectResponse(url=f"/login?next={target}", status_code=303)

    @application.exception_handler(UpstreamAuthError)
    async def _handle_upstream_auth(request: Request, exc: UpstreamAuthError) -> RedirectResponse:
        target = quote(str(request.url.path) or "/groups")
        return RedirectResponse(url=f"/login?next={target}&notice={quote(str(exc))}", status_code=303)

    application.include_router(auth_router)
    application.include_router(profile_router)
    application.include_router(proxy_router)
    return application


app = create_app()
