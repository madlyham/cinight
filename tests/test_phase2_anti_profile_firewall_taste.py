from __future__ import annotations

import httpx
import pytest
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


def _tmdb_movie(tmdb_id: int, title: str, year: int, genres: list[str], imdb_id: str, keywords=None, coll=None):
    return {
        "id": tmdb_id,
        "imdb_id": imdb_id,
        "title": title,
        "original_language": "en",
        "release_date": f"{year}-06-15",
        "runtime": 118,
        "poster_path": f"/{tmdb_id}.jpg",
        "genres": [{"id": i + 1, "name": g} for i, g in enumerate(genres)],
        "credits": {"crew": [{"job": "Director", "name": "Justin Lin"}]},
        "keywords": {"keywords": [{"name": k} for k in (keywords or [])]},
        "belongs_to_collection": coll,
        "release_dates": {
            "results": [{"iso_3166_1": "US", "release_dates": [{"type": 4, "release_date": f"{year}-08-01T00:00:00.000Z"}]}]
        },
    }


@respx.mock
async def test_per_season_ratings_drop_reasons_anti_profile_and_bayesian_taste(client):
    _login_mock(respx, "jf-root", "root", True)
    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    csrf = r_l.json()["csrf_token"]
    hdr = {"X-CSRF-Token": csrf, "Origin": "http://lacave:8088"}

    # Mock True Detective (series) + Fast 4 & Fast 5 (franchise installments)
    respx.get("https://api.themoviedb.org/3/tv/46648").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 46648,
                "name": "True Detective",
                "original_language": "en",
                "first_air_date": "2014-01-12",
                "episode_run_time": [58],
                "poster_path": "/td.jpg",
                "genres": [{"id": 80, "name": "Crime"}, {"id": 9648, "name": "Mystery"}],
                "created_by": [{"name": "Nic Pizzolatto"}],
                "keywords": {"results": []},
                "external_ids": {"tvdb_id": 270633, "imdb_id": "tt2356777"},
                "status": "Returning Series",
                "in_production": True,
                "number_of_seasons": 4,
                "seasons": [
                    {"season_number": 1, "name": "Season 1", "episode_count": 8, "air_date": "2014-01-12"},
                    {"season_number": 2, "name": "Season 2", "episode_count": 8, "air_date": "2015-06-21"},
                ],
            },
        )
    )
    coll = {"id": 9485, "name": "The Fast and the Furious Collection"}
    respx.get("https://api.themoviedb.org/3/movie/13804").mock(
        return_value=httpx.Response(200, json=_tmdb_movie(13804, "Fast & Furious", 2009, ["Action", "Crime"], "tt1013752", coll=coll))
    )
    respx.get("https://api.themoviedb.org/3/movie/51497").mock(
        return_value=httpx.Response(200, json=_tmdb_movie(51497, "Fast Five", 2011, ["Action", "Crime"], "tt1596343", coll=coll))
    )

    # Rate True Detective S1=10 (loved) and S2=2 (dropped with reasons)
    assert (
        await client.post(
            "/api/ratings",
            json={
                "media_type": "series",
                "tmdb_id": 46648,
                "season_number": 1,
                "score": 10,
                "status": "completed",
                "liked_traits": ["unreliable narrator", "tight mystery"],
                "notes": "Masterpiece",
            },
            headers=hdr,
        )
    ).status_code == 200

    assert (
        await client.post(
            "/api/ratings",
            json={
                "media_type": "series",
                "tmdb_id": 46648,
                "season_number": 2,
                "score": 2,
                "status": "dropped",
                "drop_reasons": ["snail pacing", "unearned melodrama"],
                "notes": "Dropped after ep 2",
            },
            headers=hdr,
        )
    ).status_code == 200

    # Rate Fast 4 = 5 and Fast 5 = 9
    assert (
        await client.post(
            "/api/ratings",
            json={"media_type": "movie", "tmdb_id": 13804, "season_number": 0, "score": 5, "status": "completed"},
            headers=hdr,
        )
    ).status_code == 200
    assert (
        await client.post(
            "/api/ratings",
            json={"media_type": "movie", "tmdb_id": 51497, "season_number": 0, "score": 9, "status": "completed", "liked_traits": ["high momentum"]},
            headers=hdr,
        )
    ).status_code == 200

    # Verify Taste Map summary
    taste = (await client.get("/api/taste/summary")).json()
    rule_labels = {(r["rule_type"], r["label"]): r["weight"] for r in taste["rules"]}
    assert ("green_flag", "unreliable narrator") in rule_labels
    assert rule_labels[("green_flag", "unreliable narrator")] > 0
    assert ("anti_trope", "snail pacing") in rule_labels
    assert rule_labels[("anti_trope", "snail pacing")] < 0

    # Verify Bayesian genre scores in [0, 100] and franchise/series arcs
    genres_by_name = {g["genre"]: g["score"] for g in taste["genres"]}
    assert "Action" in genres_by_name
    # Action has Fast4(5 -> -0.5) and Fast5(9 -> +3.5): sum=+3.0, C=3 -> 3/(2+3)=0.6 -> 50 + (0.6/4.5)*50 = 56.67
    assert pytest.approx(genres_by_name["Action"], abs=0.2) == 56.7

    assert any(f["collection_name"] == "The Fast and the Furious Collection" and len(f["items"]) == 2 for f in taste["franchises"])
    td_arc = next(a for a in taste["series_arcs"] if a["title"] == "True Detective")
    assert [(s["season_number"], s["score"]) for s in td_arc["seasons"]] == [(1, 10), (2, 2)]


@respx.mock
async def test_trope_firewall_dtdd_caching_red_flag_clear_unverified_and_kill_reason(client):
    _login_mock(respx, "jf-root", "root", True)
    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    csrf = r_l.json()["csrf_token"]
    hdr = {"X-CSRF-Token": csrf, "Origin": "http://lacave:8088"}

    # Add DTDD trigger rule: cheating (topic 120) and nudity (topic 200)
    assert (
        await client.post(
            "/api/taste/rules",
            json={"rule_type": "ddd_trigger", "label": "cheating subplot", "ddd_topic_id": 120, "weight": -10},
            headers=hdr,
        )
    ).status_code == 200

    # Movie 1: triggers red flag on DTDD
    respx.get("https://api.themoviedb.org/3/movie/101").mock(
        return_value=httpx.Response(200, json=_tmdb_movie(101, "Drama Trap", 2022, ["Drama"], "tt1111111"))
    )
    ddd_search = respx.get("https://www.doesthedogdie.com/dddsearch").mock(
        side_effect=lambda req: (
            httpx.Response(200, json={"items": [{"id": 9001, "name": "Drama Trap"}]})
            if req.url.params.get("imdb") == "tt1111111"
            else httpx.Response(200, json={"items": [{"id": 9002, "name": "Clean Thriller"}]})
            if req.url.params.get("imdb") == "tt2222222"
            else httpx.Response(200, json={"items": []})
        )
    )
    respx.get("https://www.doesthedogdie.com/media/9001").mock(
        return_value=httpx.Response(
            200,
            json={
                "topicItemStats": [
                    {"yesSum": 18, "noSum": 2, "topic": {"id": 120, "name": "Someone cheats"}}
                ]
            },
        )
    )
    respx.get("https://www.doesthedogdie.com/media/9002").mock(
        return_value=httpx.Response(
            200,
            json={
                "topicItemStats": [
                    {"yesSum": 1, "noSum": 20, "topic": {"id": 120, "name": "Someone cheats"}}
                ]
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/movie/102").mock(
        return_value=httpx.Response(200, json=_tmdb_movie(102, "Clean Thriller", 2023, ["Thriller"], "tt2222222"))
    )
    respx.get("https://api.themoviedb.org/3/movie/103").mock(
        return_value=httpx.Response(200, json=_tmdb_movie(103, "Indie Mystery", 2024, ["Mystery"], "tt3333333"))
    )

    # Create request for Movie 1 -> red_flag!
    r1 = await client.post(
        "/api/requests",
        json={"media_type": "movie", "tmdb_id": 101, "season_number": 0},
        headers=hdr,
    )
    assert r1.status_code == 201
    p1 = r1.json()
    assert p1["trope_scan_status"] == "red_flag"
    assert any(f["yes_sum"] == 18 for f in p1["trope_flags"])

    # Kill Movie 1 with reason -> updates status='killed' and adds anti_trope to user_taste_rules
    r_kill = await client.post(
        f"/api/pitches/{p1['id']}/kill",
        json={"reason": "cheating melodrama", "add_anti_trope": True},
        headers=hdr,
    )
    assert r_kill.status_code == 200
    assert r_kill.json()["status"] == "killed"

    # Re-scanning Movie 1 hits SQLite DTDD cache (ddd_search count does NOT increase!)
    calls_before = ddd_search.call_count
    r1_again = await client.post(
        "/api/requests",
        json={"media_type": "movie", "tmdb_id": 101, "season_number": 0},
        headers=hdr,
    )
    assert r1_again.status_code == 201
    assert ddd_search.call_count == calls_before

    # Movie 2 -> clear!
    r2 = await client.post(
        "/api/requests",
        json={"media_type": "movie", "tmdb_id": 102, "season_number": 0},
        headers=hdr,
    )
    assert r2.status_code == 201
    assert r2.json()["trope_scan_status"] == "clear"

    # Movie 3 -> not in DTDD -> honest unverified!
    r3 = await client.post(
        "/api/requests",
        json={"media_type": "movie", "tmdb_id": 103, "season_number": 0},
        headers=hdr,
    )
    assert r3.status_code == 201
    assert r3.json()["trope_scan_status"] == "unverified"
