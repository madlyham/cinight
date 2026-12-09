from __future__ import annotations

import asyncio
from datetime import date, timedelta

import httpx
import respx


def _login_mock(respx_mock, uid: str, name: str, admin: bool):
    respx_mock.post("http://jellyfin.test:8096/Users/AuthenticateByName").mock(
        return_value=httpx.Response(
            200,
            json={
                "User": {"Id": uid, "Name": name, "Policy": {"IsAdministrator": admin}},
                "AccessToken": f"tok-{name}",
            },
        )
    )
    respx_mock.post("http://jellyfin.test:8096/Sessions/Logout").mock(return_value=httpx.Response(204))


@respx.mock
async def test_admin_double_approve_cas_low_disk_and_sonarr_anti_sneak_guard(client, app):
    _login_mock(respx, "jf-root", "root", True)
    respx.get("https://www.doesthedogdie.com/dddsearch").mock(return_value=httpx.Response(200, json={"items": []}))

    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    hdr = {"X-CSRF-Token": r_l.json()["csrf_token"], "Origin": "http://lacave:8088"}

    # Finished TV series (Season 2 finished 10 days ago, Season 3 airing -> MUST NOT monitor S1 or S3!)
    today = date.today()
    done_dt = (today - timedelta(days=10)).isoformat()
    respx.get("https://api.themoviedb.org/3/tv/77701").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 77701,
                "name": "Severance Test",
                "original_language": "en",
                "first_air_date": "2022-02-18",
                "episode_run_time": [50],
                "poster_path": "/sev.jpg",
                "genres": [{"id": 878, "name": "Sci-Fi"}],
                "created_by": [],
                "keywords": {"results": []},
                "external_ids": {"tvdb_id": 371980, "imdb_id": "tt11280740"},
                "status": "Returning Series",
                "in_production": True,
                "number_of_seasons": 3,
                "next_episode_to_air": {"season_number": 3, "episode_number": 1},
                "seasons": [
                    {"season_number": 1, "name": "Season 1", "episode_count": 9, "air_date": "2022-02-18"},
                    {"season_number": 2, "name": "Season 2", "episode_count": 2, "air_date": "2025-01-17"},
                    {"season_number": 3, "name": "Season 3", "episode_count": 8, "air_date": "2027-01-01"},
                ],
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/tv/77701/season/2").mock(
        return_value=httpx.Response(
            200,
            json={
                "season_number": 2,
                "name": "Season 2",
                "episodes": [
                    {"episode_number": 1, "air_date": "2025-01-17", "episode_type": "standard"},
                    {"episode_number": 2, "air_date": done_dt, "episode_type": "finale"},
                ],
            },
        )
    )

    r_req = await client.post(
        "/api/requests",
        json={"media_type": "series", "tmdb_id": 77701, "season_number": 2},
        headers=hdr,
    )
    assert r_req.status_code == 201
    req_id = r_req.json()["id"]
    assert r_req.json()["status"] == "pending_approval"

    # Mock Sonarr endpoints and capture exact POST payload to verify anti-sneak guard!
    captured_series_post = {}
    captured_cmd_post = {}

    respx.get("http://sonarr.test:8989/api/v3/rootfolder").mock(
        return_value=httpx.Response(200, json=[{"path": "/data/tv", "freeSpace": 600 * 1024**3}])
    )
    respx.get("http://sonarr.test:8989/api/v3/qualityprofile").mock(
        return_value=httpx.Response(200, json=[{"id": 4, "name": "HD-1080p"}])
    )
    respx.get("http://sonarr.test:8989/api/v3/series").mock(return_value=httpx.Response(200, json=[]))
    respx.get("http://sonarr.test:8989/api/v3/series/lookup").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "title": "Severance Test",
                    "tvdbId": 371980,
                    "titleSlug": "severance-test",
                    "seasons": [
                        {"seasonNumber": 0, "monitored": True},
                        {"seasonNumber": 1, "monitored": True},
                        {"seasonNumber": 2, "monitored": True},
                        {"seasonNumber": 3, "monitored": True},
                    ],
                }
            ],
        )
    )

    def handle_series_post(req: httpx.Request):
        import json

        captured_series_post.update(json.loads(req.content))
        return httpx.Response(201, json={"id": 42, "title": "Severance Test", "tvdbId": 371980})

    def handle_cmd_post(req: httpx.Request):
        import json

        captured_cmd_post.update(json.loads(req.content))
        return httpx.Response(201, json={"id": 99})

    respx.post("http://sonarr.test:8989/api/v3/series").mock(side_effect=handle_series_post)
    respx.post("http://sonarr.test:8989/api/v3/command").mock(side_effect=handle_cmd_post)

    # Concurrent double-click Approve -> exactly one 202 and one 409!
    r_a1, r_a2 = await asyncio.gather(
        client.post(f"/api/admin/requests/{req_id}/approve", headers=hdr),
        client.post(f"/api/admin/requests/{req_id}/approve", headers=hdr),
    )
    assert sorted([r_a1.status_code, r_a2.status_code]) == [202, 409]

    # Drain serialized approval worker
    await app.state.request_service.process_next_approved_item()

    # Verify Sonarr Anti-Sneak Guard: ONLY season 2 monitored=True, S0/S1/S3 monitored=False!
    seasons_mon = {s["seasonNumber"]: s["monitored"] for s in captured_series_post["seasons"]}
    assert seasons_mon == {0: False, 1: False, 2: True, 3: False}
    assert captured_series_post["qualityProfileId"] == 4
    assert captured_series_post["addOptions"]["searchForMissingEpisodes"] is False
    assert captured_cmd_post == {"name": "SeasonSearch", "seriesId": 42, "seasonNumber": 2}

    # Verify DB transitioned to downloading
    all_reqs = (await client.get("/api/admin/requests")).json()["requests"]
    assert all_reqs[0]["status"] == "downloading"
    assert all_reqs[0]["arr_external_id"] == 42


@respx.mock
async def test_low_disk_aborts_radarr_approve_and_allows_retry(client, app):
    _login_mock(respx, "jf-root", "root", True)
    respx.get("https://www.doesthedogdie.com/dddsearch").mock(return_value=httpx.Response(200, json={"items": []}))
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
                "poster_path": "/plat.jpg",
                "genres": [{"id": 53, "name": "Thriller"}],
                "credits": {"crew": []},
                "keywords": {"keywords": []},
                "release_dates": {
                    "results": [{"iso_3166_1": "US", "release_dates": [{"type": 4, "release_date": "2020-03-20T00:00:00.000Z"}]}]
                },
            },
        )
    )

    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    hdr = {"X-CSRF-Token": r_l.json()["csrf_token"], "Origin": "http://lacave:8088"}

    r_req = await client.post(
        "/api/requests",
        json={"media_type": "movie", "tmdb_id": 619264, "season_number": 0},
        headers=hdr,
    )
    req_id = r_req.json()["id"]

    # Radarr reports only 10 GB free (< 50 GB floor!)
    respx.get("http://radarr.test:7878/api/v3/rootfolder").mock(
        return_value=httpx.Response(200, json=[{"path": "/data/movies", "freeSpace": 10 * 1024**3}])
    )
    respx.get("http://radarr.test:7878/api/v3/qualityprofile").mock(
        return_value=httpx.Response(200, json=[{"id": 4, "name": "HD-1080p"}])
    )
    radarr_post = respx.post("http://radarr.test:7878/api/v3/movie").mock(return_value=httpx.Response(201, json={"id": 9}))

    assert (await client.post(f"/api/admin/requests/{req_id}/approve", headers=hdr)).status_code == 202
    await app.state.request_service.process_next_approved_item()

    assert not radarr_post.called
    req_row = (await client.get("/api/admin/requests")).json()["requests"][0]
    assert req_row["status"] == "failed"
    assert "disk" in req_row["error_message"].lower()

    # Admin retry resets and re-queues
    r_retry = await client.post(f"/api/admin/requests/{req_id}/retry", headers=hdr)
    assert r_retry.status_code == 202
