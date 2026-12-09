from __future__ import annotations

from pathlib import Path
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from cinight.config import Settings
from cinight.main import create_app


TEST_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    return Settings(
        cinight_db_path=str(tmp_path / "cinight.db"),
        backup_dir=str(tmp_path / "backups"),
        session_secret=TEST_SECRET,
        cookie_secure=False,
        tz="Asia/Bangkok",
        gemini_api_key="test-gemini-key",
        gemini_model="gemini-2.5-flash",
        tmdb_api_read_token="test-tmdb-token",
        dtdd_api_key="test-dtdd-key",
        jellyfin_url="http://jellyfin.test:8096",
        jellyfin_api_key="test-jf-key",
        radarr_url="http://radarr.test:7878",
        radarr_api_key="test-radarr-key",
        radarr_quality_profile_id=4,
        radarr_root_folder="/data/movies",
        sonarr_url="http://sonarr.test:8989",
        sonarr_api_key="test-sonarr-key",
        sonarr_quality_profile_id=4,
        sonarr_root_folder="/data/tv",
        enable_background_tasks=False,
    )


@pytest_asyncio.fixture
async def app(test_settings: Settings):
    application = create_app(test_settings)
    async with application.router.lifespan_context(application):
        yield application


@pytest_asyncio.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://lacave:8088") as ac:
        yield ac
