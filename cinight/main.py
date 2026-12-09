from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import logging
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import httpx

from cinight.auth import LoginRateLimiter
from cinight.clients.arr import ArrClient
from cinight.clients.dtdd import DTDDClient
from cinight.clients.jellyfin import JellyfinClient
from cinight.clients.router import build_omni_router
from cinight.clients.tmdb import TMDBClient
from cinight.config import Settings
from cinight.db import Database
from cinight.routes import api as api_routes
from cinight.routes import pages as page_routes
from cinight.services.chat import ChatService
from cinight.services.firewall import TropeFirewallService
from cinight.services.radar import RadarService
from cinight.services.ratings import RatingService
from cinight.services.requests import RequestService
from cinight.services.sync import SyncService
from cinight.services.taste import TasteService


logger = logging.getLogger("cinight")
ROOT_DIR = Path(__file__).resolve().parent.parent

CSP_HEADER = (
    "default-src 'self'; "
    "img-src 'self' https://image.tmdb.org data:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'"
)


async def _supervised_loop(name: str, interval_seconds: int, fn) -> None:
    while True:
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background task %s error: %s", name, exc)
        await asyncio.sleep(interval_seconds)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        http_client = httpx.AsyncClient()
        db = Database(cfg.cinight_db_path, cfg.backup_dir)
        await db.init()

        jf = JellyfinClient(cfg.jellyfin_url, cfg.jellyfin_api_key, http_client)
        tmdb = TMDBClient(cfg.tmdb_api_read_token, http_client)
        dtdd = DTDDClient(cfg.dtdd_api_key, http_client)
        arr = ArrClient(
            cfg.radarr_url,
            cfg.radarr_api_key,
            cfg.radarr_quality_profile_id,
            cfg.radarr_root_folder,
            cfg.sonarr_url,
            cfg.sonarr_api_key,
            cfg.sonarr_quality_profile_id,
            cfg.sonarr_root_folder,
            http_client,
        )
        llm_router = build_omni_router(cfg, http_client)

        taste_service = TasteService(db)
        rating_service = RatingService(db, tmdb)
        radar_service = RadarService(db, tmdb, cfg)
        firewall_service = TropeFirewallService(db, tmdb, dtdd, taste_service)
        request_service = RequestService(db, tmdb, radar_service, firewall_service, arr, cfg)
        sync_service = SyncService(db, jf, tmdb, arr)
        chat_service = ChatService(db, llm_router, tmdb, rating_service, taste_service, request_service, cfg)

        await request_service.recover_orphaned_searching()

        app.state.settings = cfg
        app.state.db = db
        app.state.http = http_client
        app.state.login_limiter = LoginRateLimiter()
        app.state.jellyfin_client = jf
        app.state.tmdb_client = tmdb
        app.state.dtdd_client = dtdd
        app.state.arr_client = arr
        app.state.llm_router = llm_router
        app.state.gemini_client = llm_router
        app.state.taste_service = taste_service
        app.state.rating_service = rating_service
        app.state.radar_service = radar_service
        app.state.firewall_service = firewall_service
        app.state.request_service = request_service
        app.state.sync_service = sync_service
        app.state.chat_service = chat_service
        app.state.templates = Jinja2Templates(directory=str(ROOT_DIR / "templates"))

        tasks: list[asyncio.Task] = []
        if cfg.enable_background_tasks:
            tasks.append(asyncio.create_task(request_service.run_worker_forever()))
            tasks.append(asyncio.create_task(_supervised_loop("jellyfin_sync", 300, sync_service.sync_jellyfin_once)))
            tasks.append(asyncio.create_task(_supervised_loop("arr_downloads", 120, sync_service.poll_arr_downloads_once)))
            tasks.append(asyncio.create_task(_supervised_loop("series_radar", 3600 * 6, radar_service.refresh_ongoing_series)))

            last_backup_day = {"day": ""}

            async def _daily_backup() -> None:
                today = datetime.now(cfg.zoneinfo).strftime("%Y-%m-%d")
                if last_backup_day["day"] != today:
                    await db.run_backup(retain_days=14)
                    last_backup_day["day"] = today

            tasks.append(asyncio.create_task(_supervised_loop("daily_backup", 3600, _daily_backup)))

        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await http_client.aclose()

    app = FastAPI(title="Cinight", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = CSP_HEADER
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    static_dir = ROOT_DIR / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(api_routes.router)
    app.include_router(page_routes.router)
    return app


def _default_app() -> FastAPI:
    return create_app()


# Uvicorn entrypoint (`uvicorn cinight.main:app`) — instantiated lazily when run directly
if __name__ != "__main__":
    try:
        app = create_app()
    except Exception:
        # Allows tests to import create_app without requiring a production .env file
        app = None  # type: ignore[assignment]
