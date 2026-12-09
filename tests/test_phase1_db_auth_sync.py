from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest
import respx

from cinight.config import Settings
from cinight.db import Database


def _mock_jellyfin_login(respx_mock, user_id: str, username: str, is_admin: bool):
    respx_mock.post("http://jellyfin.test:8096/Users/AuthenticateByName").mock(
        return_value=httpx.Response(
            200,
            json={
                "User": {
                    "Id": user_id,
                    "Name": username,
                    "Policy": {"IsAdministrator": is_admin, "IsDisabled": False},
                },
                "AccessToken": f"temp-token-{username}",
            },
        )
    )
    return respx_mock.post("http://jellyfin.test:8096/Sessions/Logout").mock(
        return_value=httpx.Response(204)
    )


def test_config_rejects_short_session_secret():
    with pytest.raises(ValueError, match="SESSION_SECRET"):
        Settings(session_secret="too-short")


async def test_migrations_pragmas_and_online_backup(tmp_path: Path):
    db_path = tmp_path / "test.db"
    backup_dir = tmp_path / "backups"
    db = Database(str(db_path), str(backup_dir))
    await db.init()

    async with db.connect() as conn:
        fk = (await (await conn.execute("PRAGMA foreign_keys")).fetchone())[0]
        jm = (await (await conn.execute("PRAGMA journal_mode")).fetchone())[0]
        bt = (await (await conn.execute("PRAGMA busy_timeout")).fetchone())[0]
        tables = {
            r[0]
            for r in await (
                await conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
        }
    assert fk == 1
    assert jm.lower() == "wal"
    assert bt >= 5000
    expected = {
        "schema_migrations",
        "users",
        "sessions",
        "media_items",
        "seasons",
        "user_watch_progress",
        "ratings",
        "user_taste_rules",
        "pitch_requests",
        "chat_messages",
    }
    assert expected.issubset(tables)

    # Idempotent re-init
    await db.init()

    # Backup + retention pruning
    old_file = backup_dir / "cinight-20200101.db"
    backup_dir.mkdir(parents=True, exist_ok=True)
    old_file.write_text("old")
    out = await db.run_backup(retain_days=14)
    assert out.exists()
    assert not old_file.exists()
    check = sqlite3.connect(str(out))
    assert check.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] >= 1
    check.close()


async def test_health_no_auth_and_csp_headers(client):
    r = await client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["db_ok"] is True

    login_page = await client.get("/login")
    assert login_page.status_code == 200
    csp = login_page.headers.get("content-security-policy", "")
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp


@respx.mock
async def test_auth_login_logout_revocation_csrf_and_idor(client, app):
    logout_route = _mock_jellyfin_login(respx, "jf-root", "root", is_admin=True)

    # Unauthenticated routing contract
    r_page = await client.get("/vault", follow_redirects=False)
    assert r_page.status_code == 302
    assert "/login" in r_page.headers["location"]

    r_htmx = await client.get("/vault", headers={"HX-Request": "true"})
    assert r_htmx.status_code == 204
    assert r_htmx.headers.get("HX-Redirect") == "/login"

    r_api = await client.get("/api/vault")
    assert r_api.status_code == 401

    # Login succeeds and immediately calls Jellyfin /Sessions/Logout
    r_login = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "secret"},
        headers={"Origin": "http://lacave:8088"},
    )
    assert r_login.status_code == 200
    assert logout_route.called
    csrf_token = r_login.json()["csrf_token"]
    assert csrf_token

    # Missing CSRF blocked
    r_no_csrf = await client.post(
        "/api/vault/manual",
        json={"media_type": "movie", "tmdb_id": 619264, "season_number": 0, "status": "completed"},
    )
    assert r_no_csrf.status_code == 403

    # Cross-origin blocked even with CSRF
    r_bad_origin = await client.post(
        "/api/auth/logout",
        headers={"X-CSRF-Token": csrf_token, "Origin": "https://evil.example"},
    )
    assert r_bad_origin.status_code == 403

    # Logout immediately revokes session cookie
    saved_cookie = client.cookies.get("cinight_session")
    r_out = await client.post(
        "/api/auth/logout",
        headers={"X-CSRF-Token": csrf_token, "Origin": "http://lacave:8088"},
    )
    assert r_out.status_code == 204

    client.cookies.set("cinight_session", saved_cookie)
    assert (await client.get("/api/me")).status_code == 401


@respx.mock
async def test_login_bad_creds_unreachable_and_rate_limit(client):
    respx.post("http://jellyfin.test:8096/Users/AuthenticateByName").mock(
        side_effect=httpx.ConnectError("down")
    )
    r_down = await client.post(
        "/api/auth/login",
        json={"username": "Long", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    assert r_down.status_code == 503

    respx.post("http://jellyfin.test:8096/Users/AuthenticateByName").mock(
        return_value=httpx.Response(401)
    )
    for _ in range(10):
        r = await client.post(
            "/api/auth/login",
            json={"username": "Long", "password": "wrong"},
            headers={"Origin": "http://lacave:8088"},
        )
        assert r.status_code == 401
    r_limited = await client.post(
        "/api/auth/login",
        json={"username": "Long", "password": "wrong"},
        headers={"Origin": "http://lacave:8088"},
    )
    assert r_limited.status_code == 429


@respx.mock
async def test_idor_and_non_admin_guard(app):
    # Login as root (admin) and Long (guest) in separate clients
    from httpx import ASGITransport, AsyncClient

    _mock_jellyfin_login(respx, "jf-root", "root", is_admin=True)
    respx.get("https://api.themoviedb.org/3/movie/619264").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 619264,
                "imdb_id": "tt8228288",
                "title": "The Platform",
                "original_language": "es",
                "release_date": "2019-11-08",
                "runtime": 94,
                "poster_path": "/platform.jpg",
                "genres": [{"id": 878, "name": "Science Fiction"}, {"id": 53, "name": "Thriller"}],
                "credits": {"crew": [{"job": "Director", "name": "Galder Gaztelu-Urrutia"}]},
                "keywords": {"keywords": [{"name": "prison"}]},
                "release_dates": {"results": []},
            },
        )
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://lacave:8088") as c_root:
        r_l = await c_root.post(
            "/api/auth/login",
            json={"username": "root", "password": "pw"},
            headers={"Origin": "http://lacave:8088"},
        )
        csrf_root = r_l.json()["csrf_token"]
        r_rate = await c_root.post(
            "/api/ratings",
            json={
                "media_type": "movie",
                "tmdb_id": 619264,
                "season_number": 0,
                "score": 9,
                "status": "completed",
                "liked_traits": ["strict game rules", "high momentum"],
                "notes": "Tense social metaphor",
            },
            headers={"X-CSRF-Token": csrf_root, "Origin": "http://lacave:8088"},
        )
        assert r_rate.status_code == 200
        rating_id = r_rate.json()["id"]

    _mock_jellyfin_login(respx, "jf-long", "Long", is_admin=False)
    async with AsyncClient(transport=transport, base_url="http://lacave:8088") as c_long:
        r_l2 = await c_long.post(
            "/api/auth/login",
            json={"username": "Long", "password": "pw"},
            headers={"Origin": "http://lacave:8088"},
        )
        csrf_long = r_l2.json()["csrf_token"]

        # Non-admin blocked from admin endpoint
        assert (await c_long.get("/api/admin/requests")).status_code == 403

        # Guest cannot delete root's rating (IDOR)
        r_del = await c_long.delete(
            f"/api/ratings/{rating_id}",
            headers={"X-CSRF-Token": csrf_long, "Origin": "http://lacave:8088"},
        )
        assert r_del.status_code == 404


@respx.mock
async def test_jellyfin_sync_series_mapping_skips_specials_survives_deletes_and_cold_start(app):
    # Mock Jellyfin users + movies + series + episodes (including Season 0 Special + null LastPlayedDate)
    respx.get("http://jellyfin.test:8096/Users").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"Id": "jf-root", "Name": "root", "Policy": {"IsAdministrator": True, "IsDisabled": False}},
                {"Id": "jf-long", "Name": "Long", "Policy": {"IsAdministrator": False, "IsDisabled": False}},
            ],
        )
    )
    respx.get("http://jellyfin.test:8096/Items").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={
                "Items": (
                    [
                        {
                            "Id": "m-plat",
                            "Name": "The Platform",
                            "ProductionYear": 2019,
                            "DateCreated": "2026-12-08T10:29:00Z",
                            "RunTimeTicks": 56400000000,
                            "ProviderIds": {"Tmdb": "619264", "Imdb": "tt8228288"},
                        }
                    ]
                    if req.url.params.get("IncludeItemTypes") == "Movie"
                    else [
                        {
                            "Id": "s-dark",
                            "Name": "Dark",
                            "ProductionYear": 2017,
                            "DateCreated": "2026-12-05T13:00:00Z",
                            "ProviderIds": {"Tmdb": "70523", "Tvdb": "334824", "Imdb": "tt5753856"},
                        }
                    ]
                    if req.url.params.get("IncludeItemTypes") == "Series"
                    else [
                        {"Id": "ep-0", "SeriesId": "s-dark", "ParentIndexNumber": 0, "IndexNumber": 1},
                        {"Id": "ep-1", "SeriesId": "s-dark", "ParentIndexNumber": 1, "IndexNumber": 1},
                        {"Id": "ep-2", "SeriesId": "s-dark", "ParentIndexNumber": 1, "IndexNumber": 2},
                    ]
                ),
                "TotalRecordCount": 1 if req.url.params.get("IncludeItemTypes") != "Episode" else 3,
            },
        )
    )
    respx.get("http://jellyfin.test:8096/Users/jf-root/Items").mock(
        return_value=httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "Id": "m-plat",
                        "Type": "Movie",
                        "Name": "The Platform",
                        "RunTimeTicks": 56400000000,
                        "ProviderIds": {"Tmdb": "619264"},
                        "UserData": {"Played": True, "LastPlayedDate": "2026-12-01T10:00:00Z"},
                    },
                    # Season 0 special must be ignored
                    {
                        "Id": "ep-0",
                        "Type": "Episode",
                        "SeriesId": "s-dark",
                        "ParentIndexNumber": 0,
                        "IndexNumber": 1,
                        "UserData": {"Played": True, "LastPlayedDate": None},
                    },
                    # Null LastPlayedDate (marked played manually)
                    {
                        "Id": "ep-1",
                        "Type": "Episode",
                        "SeriesId": "s-dark",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 1,
                        "UserData": {"Played": True, "LastPlayedDate": None},
                    },
                    {
                        "Id": "ep-2",
                        "Type": "Episode",
                        "SeriesId": "s-dark",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 2,
                        "UserData": {"Played": True, "LastPlayedDate": "2099-01-01T10:00:00Z"},
                    },
                ],
                "TotalRecordCount": 4,
            },
        )
    )
    respx.get("http://jellyfin.test:8096/Users/jf-long/Items").mock(
        return_value=httpx.Response(200, json={"Items": [], "TotalRecordCount": 0})
    )
    respx.get("https://api.themoviedb.org/3/movie/619264").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 619264,
                "imdb_id": "tt8228288",
                "title": "The Platform",
                "original_language": "es",
                "release_date": "2019-11-08",
                "runtime": 94,
                "poster_path": "/platform.jpg",
                "genres": [{"id": 878, "name": "Science Fiction"}],
                "credits": {"crew": []},
                "keywords": {"keywords": []},
                "release_dates": {"results": []},
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/tv/70523").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 70523,
                "name": "Dark",
                "original_language": "de",
                "first_air_date": "2017-12-01",
                "episode_run_time": [53],
                "poster_path": "/dark.jpg",
                "genres": [{"id": 9648, "name": "Mystery"}],
                "created_by": [{"name": "Baran bo Odar"}],
                "keywords": {"results": []},
                "external_ids": {"tvdb_id": 334824, "imdb_id": "tt5753856"},
                "status": "Ended",
                "in_production": False,
                "number_of_seasons": 1,
                "seasons": [{"season_number": 1, "name": "Season 1", "episode_count": 2, "air_date": "2017-12-01"}],
            },
        )
    )

    sync_service = app.state.sync_service
    await sync_service.sync_jellyfin_once()
    # Running twice with null LastPlayedDate must stay idempotent
    await sync_service.sync_jellyfin_once()

    async with app.state.db.connect() as conn:
        rows = await (
            await conn.execute(
                """
                SELECT m.media_type, m.tmdb_id, uwp.season_number, uwp.watched_episodes,
                       uwp.is_completed, uwp.completed_at, m.in_jellyfin_library
                FROM user_watch_progress uwp
                JOIN media_items m ON m.id = uwp.media_item_id
                ORDER BY m.media_type, uwp.season_number
                """
            )
        ).fetchall()

    # Must contain movie(619264, season=0) and series(70523, season=1), NEVER series season=0
    assert len(rows) == 2
    movie_row = next(r for r in rows if r[0] == "movie")
    series_row = next(r for r in rows if r[0] == "series")
    assert movie_row[2] == 0 and movie_row[4] == 1 and movie_row[6] == 1
    # Historical movie watched before app_live_since must NOT trigger proactive prompt (completed_at is None)
    assert movie_row[5] is None
    # Dark S01 completed in 2099 (after live watermark) DOES trigger proactive prompt
    assert series_row[2] == 1 and series_row[3] == 2 and series_row[4] == 1 and series_row[5] is not None

    # Simulate Maintainerr deleting The Platform from Jellyfin -> watch history survives!
    respx.get("http://jellyfin.test:8096/Items").mock(
        return_value=httpx.Response(200, json={"Items": [], "TotalRecordCount": 0})
    )
    respx.get("http://jellyfin.test:8096/Users/jf-root/Items").mock(
        return_value=httpx.Response(200, json={"Items": [], "TotalRecordCount": 0})
    )
    await sync_service.sync_jellyfin_once()

    async with app.state.db.connect() as conn:
        m_row = await (
            await conn.execute("SELECT in_jellyfin_library FROM media_items WHERE tmdb_id = 619264")
        ).fetchone()
        cnt = await (
            await conn.execute("SELECT COUNT(*) FROM user_watch_progress")
        ).fetchone()
    assert m_row[0] == 0
    assert cnt[0] == 2


@respx.mock
async def test_jellyfin_client_sends_modern_authorization_headers(app):
    """Jellyfin 11+/12+ requires Authorization: MediaBrowser ... instead of legacy X-Emby-* headers."""
    auth_route = respx.post("http://jellyfin.test:8096/Users/AuthenticateByName").mock(
        return_value=httpx.Response(
            200,
            json={
                "User": {"Id": "jf-1", "Name": "root", "Policy": {"IsAdministrator": True}},
                "AccessToken": "tok-abc",
            },
        )
    )
    logout_route = respx.post("http://jellyfin.test:8096/Sessions/Logout").mock(return_value=httpx.Response(204))
    users_route = respx.get("http://jellyfin.test:8096/Users").mock(return_value=httpx.Response(200, json=[]))

    jf = app.state.jellyfin_client
    await jf.authenticate_user("root", "pw")
    await jf.list_users()

    auth_hdr = auth_route.calls[0].request.headers.get("authorization", "")
    assert auth_hdr.startswith('MediaBrowser Client="Cinight"')
    logout_hdr = logout_route.calls[0].request.headers.get("authorization", "")
    assert logout_hdr == 'MediaBrowser Token="tok-abc"'
    users_hdr = users_route.calls[0].request.headers.get("authorization", "")
    assert users_hdr == 'MediaBrowser Token="test-jf-key"'

