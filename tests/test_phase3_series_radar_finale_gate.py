from __future__ import annotations

from datetime import date, timedelta

import httpx
import respx

from cinight.services.radar import classify_season_airing_status


def test_season_airing_gate_handles_all_edge_cases():
    today = date(2026, 12, 8)

    # 1. Future start -> announced
    assert (
        classify_season_airing_status(
            series_status="Returning Series",
            in_production=True,
            next_episode_to_air={"season_number": 4, "episode_number": 1},
            season_number=4,
            episodes=[{"episode_number": 1, "air_date": "2027-01-15", "episode_type": "standard"}],
            today_utc=today,
            buffer_days=2,
        )
        == "announced"
    )

    # 2. Only Ep 1/8 out -> airing (NEVER download!)
    assert (
        classify_season_airing_status(
            series_status="Returning Series",
            in_production=True,
            next_episode_to_air={"season_number": 4, "episode_number": 2},
            season_number=4,
            episodes=[
                {"episode_number": 1, "air_date": "2026-12-01", "episode_type": "standard"},
                {"episode_number": 2, "air_date": "2026-12-15", "episode_type": "standard"},
            ],
            today_utc=today,
            buffer_days=2,
        )
        == "airing"
    )

    # 3. Incomplete TMDB schedule trap: Eps 1-4 aired 3 days ago, episode_type='standard', in_production=True -> STILL airing!
    assert (
        classify_season_airing_status(
            series_status="Returning Series",
            in_production=True,
            next_episode_to_air=None,
            season_number=4,
            episodes=[
                {"episode_number": 1, "air_date": "2026-11-14", "episode_type": "standard"},
                {"episode_number": 4, "air_date": "2026-12-05", "episode_type": "standard"},
            ],
            today_utc=today,
            buffer_days=2,
        )
        == "airing"
    )

    # 4. Confirmed finale 1 day ago (inside 48h buffer) -> still airing
    assert (
        classify_season_airing_status(
            series_status="Returning Series",
            in_production=True,
            next_episode_to_air=None,
            season_number=4,
            episodes=[
                {"episode_number": 1, "air_date": "2026-11-01", "episode_type": "standard"},
                {"episode_number": 8, "air_date": "2026-12-07", "episode_type": "finale"},
            ],
            today_utc=today,
            buffer_days=2,
        )
        == "airing"
    )

    # 5. Confirmed finale 3 days ago (past 48h buffer) -> finished_airing!
    assert (
        classify_season_airing_status(
            series_status="Returning Series",
            in_production=True,
            next_episode_to_air=None,
            season_number=4,
            episodes=[
                {"episode_number": 1, "air_date": "2026-11-01", "episode_type": "standard"},
                {"episode_number": 8, "air_date": "2026-12-05", "episode_type": "finale"},
            ],
            today_utc=today,
            buffer_days=2,
        )
        == "finished_airing"
    )

    # 6. Safe 14-day fallback when TMDB forgets episode_type='finale'
    assert (
        classify_season_airing_status(
            series_status="Returning Series",
            in_production=True,
            next_episode_to_air=None,
            season_number=4,
            episodes=[
                {"episode_number": 1, "air_date": "2026-10-01", "episode_type": "standard"},
                {"episode_number": 8, "air_date": "2026-11-20", "episode_type": "standard"},
            ],
            today_utc=today,
            buffer_days=2,
        )
        == "finished_airing"
    )


@respx.mock
async def test_airing_season_queues_waiting_for_finale_and_auto_promotes_on_completion(client, app):
    respx.post("http://jellyfin.test:8096/Users/AuthenticateByName").mock(
        return_value=httpx.Response(
            200,
            json={
                "User": {"Id": "jf-long", "Name": "Long", "Policy": {"IsAdministrator": False}},
                "AccessToken": "tok-long",
            },
        )
    )
    respx.post("http://jellyfin.test:8096/Sessions/Logout").mock(return_value=httpx.Response(204))
    respx.get("https://www.doesthedogdie.com/dddsearch").mock(return_value=httpx.Response(200, json={"items": []}))

    today = date.today()
    ep1 = (today - timedelta(days=5)).isoformat()
    ep2_future = (today + timedelta(days=9)).isoformat()

    respx.get("https://api.themoviedb.org/3/tv/99901").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 99901,
                "name": "Cyber Future",
                "original_language": "en",
                "first_air_date": "2024-01-01",
                "episode_run_time": [45],
                "poster_path": "/cf.jpg",
                "genres": [{"id": 878, "name": "Sci-Fi"}],
                "created_by": [],
                "keywords": {"results": []},
                "external_ids": {"tvdb_id": 88801, "imdb_id": "tt99901"},
                "status": "Returning Series",
                "in_production": True,
                "number_of_seasons": 2,
                "next_episode_to_air": {"season_number": 2, "episode_number": 2},
                "seasons": [
                    {"season_number": 1, "name": "Season 1", "episode_count": 8, "air_date": "2024-01-01"},
                    {"season_number": 2, "name": "Season 2", "episode_count": 2, "air_date": ep1},
                ],
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/tv/99901/season/2").mock(
        return_value=httpx.Response(
            200,
            json={
                "season_number": 2,
                "name": "Season 2",
                "episodes": [
                    {"episode_number": 1, "air_date": ep1, "episode_type": "standard"},
                    {"episode_number": 2, "air_date": ep2_future, "episode_type": "finale"},
                ],
            },
        )
    )

    r_l = await client.post(
        "/api/auth/login",
        json={"username": "Long", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    hdr = {"X-CSRF-Token": r_l.json()["csrf_token"], "Origin": "http://lacave:8088"}

    # Requesting airing Season 2 MUST NOT go to pending_approval; must enter waiting_for_finale!
    r_req = await client.post(
        "/api/requests",
        json={"media_type": "series", "tmdb_id": 99901, "season_number": 2},
        headers=hdr,
    )
    assert r_req.status_code == 201
    req_data = r_req.json()
    assert req_data["status"] == "waiting_for_finale"

    # Now finale aired 4 days ago -> daily radar refresh auto-promotes waiting_for_finale -> pending_approval!
    ep2_done = (today - timedelta(days=4)).isoformat()
    respx.get("https://api.themoviedb.org/3/tv/99901").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 99901,
                "name": "Cyber Future",
                "original_language": "en",
                "first_air_date": "2024-01-01",
                "episode_run_time": [45],
                "poster_path": "/cf.jpg",
                "genres": [{"id": 878, "name": "Sci-Fi"}],
                "created_by": [],
                "keywords": {"results": []},
                "external_ids": {"tvdb_id": 88801, "imdb_id": "tt99901"},
                "status": "Returning Series",
                "in_production": True,
                "number_of_seasons": 2,
                "next_episode_to_air": None,
                "seasons": [
                    {"season_number": 1, "name": "Season 1", "episode_count": 8, "air_date": "2024-01-01"},
                    {"season_number": 2, "name": "Season 2", "episode_count": 2, "air_date": ep1},
                ],
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/tv/99901/season/2").mock(
        return_value=httpx.Response(
            200,
            json={
                "season_number": 2,
                "name": "Season 2",
                "episodes": [
                    {"episode_number": 1, "air_date": ep1, "episode_type": "standard"},
                    {"episode_number": 2, "air_date": ep2_done, "episode_type": "finale"},
                ],
            },
        )
    )

    promoted = await app.state.radar_service.refresh_ongoing_series()
    assert promoted == 1

    reqs = (await client.get("/api/requests")).json()["own"]
    assert reqs[0]["status"] == "pending_approval"
