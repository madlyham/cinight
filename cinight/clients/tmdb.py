from __future__ import annotations

import asyncio
from datetime import date, timedelta
import json
import re
from typing import Any

import httpx

from cinight.config import utc_now_iso
from cinight.db import Database


TMDB_BASE = "https://api.themoviedb.org/3"
POSTER_RE = re.compile(r"^/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)


def sanitize_poster_path(path: str | None) -> str | None:
    if not path or not isinstance(path, str):
        return None
    return path if POSTER_RE.match(path) else None


def extract_digital_release_date(movie_payload: dict[str, Any]) -> str | None:
    """Return earliest Digital (4) or Physical (5) release date, else Theatrical + 45d."""
    candidates: list[str] = []
    rel_block = (movie_payload.get("release_dates") or {}).get("results") or []
    for country in rel_block:
        for entry in country.get("release_dates") or []:
            if entry.get("type") in (4, 5) and entry.get("release_date"):
                candidates.append(str(entry["release_date"])[:10])
    if candidates:
        return min(candidates)

    theatrical = movie_payload.get("release_date")
    if theatrical and len(str(theatrical)) >= 10:
        try:
            d = date.fromisoformat(str(theatrical)[:10])
            return (d + timedelta(days=45)).isoformat()
        except ValueError:
            return None
    return None


def extract_movie_certification(movie_payload: dict[str, Any]) -> str | None:
    rel_block = (movie_payload.get("release_dates") or {}).get("results") or []
    for preferred in ("US", None):
        for country in rel_block:
            if preferred and country.get("iso_3166_1") != preferred:
                continue
            for entry in country.get("release_dates") or []:
                cert = (entry.get("certification") or "").strip()
                if cert:
                    return cert
    return None


class TMDBClient:
    def __init__(self, read_token: str, http: httpx.AsyncClient) -> None:
        self.read_token = read_token
        self.http = http

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.read_token}",
            "Accept": "application/json",
        }

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(2):
            resp = await self.http.get(
                f"{TMDB_BASE}{path}",
                params=params,
                headers=self._headers(),
                timeout=15.0,
            )
            if resp.status_code == 429 and attempt == 0:
                retry_after = min(5.0, float(resp.headers.get("Retry-After", "1")))
                await asyncio.sleep(retry_after)
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError("TMDB request failed after retry")

    async def search(self, query: str, media_type: str, year: int | None = None) -> list[dict[str, Any]]:
        endpoint = "/search/movie" if media_type == "movie" else "/search/tv"
        params: dict[str, Any] = {"query": query, "include_adult": "false"}
        if year:
            params["year" if media_type == "movie" else "first_air_date_year"] = year
        data = await self._get_json(endpoint, params=params)
        results = []
        for item in (data.get("results") or [])[:8]:
            raw_date = item.get("release_date") if media_type == "movie" else item.get("first_air_date")
            rel_year = int(str(raw_date)[:4]) if raw_date and len(str(raw_date)) >= 4 and str(raw_date)[:4].isdigit() else None
            results.append(
                {
                    "tmdb_id": int(item["id"]),
                    "media_type": media_type,
                    "title": item.get("title") or item.get("name") or "",
                    "release_year": rel_year,
                    "poster_path": sanitize_poster_path(item.get("poster_path")),
                    "overview": (item.get("overview") or "")[:240],
                }
            )
        return results

    async def get_movie(self, tmdb_id: int) -> dict[str, Any]:
        return await self._get_json(
            f"/movie/{tmdb_id}",
            params={"append_to_response": "credits,keywords,release_dates"},
        )

    async def get_tv(self, tmdb_id: int) -> dict[str, Any]:
        return await self._get_json(
            f"/tv/{tmdb_id}",
            params={"append_to_response": "external_ids,credits,keywords,content_ratings"},
        )

    async def get_tv_season(self, tmdb_id: int, season_number: int) -> dict[str, Any]:
        return await self._get_json(f"/tv/{tmdb_id}/season/{season_number}")

    async def discover(
        self,
        media_type: str = "movie",
        with_genres: list[int] | None = None,
        without_genres: list[int] | None = None,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        endpoint = "/discover/movie" if media_type == "movie" else "/discover/tv"
        params: dict[str, Any] = {
            "sort_by": "vote_average.desc",
            "vote_count.gte": 300,
            "include_adult": "false",
            "page": page,
        }
        if with_genres:
            params["with_genres"] = "|".join(str(g) for g in with_genres[:3])
        if without_genres:
            params["without_genres"] = ",".join(str(g) for g in without_genres[:5])
        data = await self._get_json(endpoint, params=params)
        return (data.get("results") or [])[:12]

    async def ensure_media_item(self, db: Database, media_type: str, tmdb_id: int, force_refresh: bool = False) -> dict[str, Any]:
        async with db.connect() as conn:
            existing = await (
                await conn.execute(
                    "SELECT * FROM media_items WHERE media_type = ? AND tmdb_id = ?",
                    (media_type, tmdb_id),
                )
            ).fetchone()
            if existing and not force_refresh:
                return dict(existing)

        now = utc_now_iso()
        if media_type == "movie":
            raw = await self.get_movie(tmdb_id)
            title = raw.get("title") or raw.get("original_title") or f"Movie {tmdb_id}"
            raw_date = raw.get("release_date") or ""
            release_year = int(raw_date[:4]) if len(raw_date) >= 4 and raw_date[:4].isdigit() else None
            genres = [g["name"] for g in (raw.get("genres") or []) if g.get("name")]
            crew = (raw.get("credits") or {}).get("crew") or []
            directors = [c["name"] for c in crew if c.get("job") == "Director" and c.get("name")][:3]
            kw_list = (raw.get("keywords") or {}).get("keywords") or []
            keywords = [k["name"].lower() for k in kw_list if k.get("name")][:25]
            coll = raw.get("belongs_to_collection") or {}
            digital_date = extract_digital_release_date(raw)
            cert = extract_movie_certification(raw)
            runtime = raw.get("runtime")
            imdb_id = raw.get("imdb_id")
            tvdb_id = None
            series_status = None
            in_production = 0
            total_seasons = None
            seasons_raw: list[dict[str, Any]] = []
        else:
            raw = await self.get_tv(tmdb_id)
            title = raw.get("name") or raw.get("original_name") or f"Series {tmdb_id}"
            raw_date = raw.get("first_air_date") or ""
            release_year = int(raw_date[:4]) if len(raw_date) >= 4 and raw_date[:4].isdigit() else None
            genres = [g["name"] for g in (raw.get("genres") or []) if g.get("name")]
            directors = [c["name"] for c in (raw.get("created_by") or []) if c.get("name")][:3]
            kw_list = (raw.get("keywords") or {}).get("results") or []
            keywords = [k["name"].lower() for k in kw_list if k.get("name")][:25]
            coll = {}
            digital_date = None
            ratings_res = (raw.get("content_ratings") or {}).get("results") or []
            cert = next((r.get("rating") for r in ratings_res if r.get("iso_3166_1") == "US" and r.get("rating")), None)
            run_times = raw.get("episode_run_time") or []
            runtime = int(run_times[0]) if run_times else None
            ext = raw.get("external_ids") or {}
            imdb_id = ext.get("imdb_id")
            tvdb_id = int(ext["tvdb_id"]) if ext.get("tvdb_id") else None
            series_status = raw.get("status")
            in_production = 1 if raw.get("in_production") else 0
            total_seasons = int(raw.get("number_of_seasons") or 0)
            seasons_raw = [s for s in (raw.get("seasons") or []) if int(s.get("season_number") or 0) >= 1]

        poster = sanitize_poster_path(raw.get("poster_path"))
        async with db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO media_items(
                    media_type, tmdb_id, tvdb_id, imdb_id, title, original_language,
                    release_year, digital_release_date, runtime_minutes, poster_path,
                    genres_json, directors_json, keywords_json, certification,
                    collection_id, collection_name, series_status, in_production,
                    total_seasons, metadata_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(media_type, tmdb_id) DO UPDATE SET
                    tvdb_id = COALESCE(excluded.tvdb_id, media_items.tvdb_id),
                    imdb_id = COALESCE(excluded.imdb_id, media_items.imdb_id),
                    title = excluded.title,
                    original_language = excluded.original_language,
                    release_year = excluded.release_year,
                    digital_release_date = COALESCE(excluded.digital_release_date, media_items.digital_release_date),
                    runtime_minutes = COALESCE(excluded.runtime_minutes, media_items.runtime_minutes),
                    poster_path = COALESCE(excluded.poster_path, media_items.poster_path),
                    genres_json = excluded.genres_json,
                    directors_json = excluded.directors_json,
                    keywords_json = excluded.keywords_json,
                    certification = COALESCE(excluded.certification, media_items.certification),
                    collection_id = COALESCE(excluded.collection_id, media_items.collection_id),
                    collection_name = COALESCE(excluded.collection_name, media_items.collection_name),
                    series_status = COALESCE(excluded.series_status, media_items.series_status),
                    in_production = excluded.in_production,
                    total_seasons = COALESCE(excluded.total_seasons, media_items.total_seasons),
                    metadata_updated_at = excluded.metadata_updated_at
                """,
                (
                    media_type,
                    tmdb_id,
                    tvdb_id,
                    imdb_id,
                    title,
                    raw.get("original_language"),
                    release_year,
                    digital_date,
                    runtime,
                    poster,
                    json.dumps(genres),
                    json.dumps(directors),
                    json.dumps(keywords),
                    cert,
                    coll.get("id"),
                    coll.get("name"),
                    series_status,
                    in_production,
                    total_seasons,
                    now,
                ),
            )
            row = await (
                await conn.execute(
                    "SELECT * FROM media_items WHERE media_type = ? AND tmdb_id = ?",
                    (media_type, tmdb_id),
                )
            ).fetchone()
            media_id = row["id"]
            for s in seasons_raw:
                snum = int(s["season_number"])
                await conn.execute(
                    """
                    INSERT INTO seasons(
                        media_item_id, season_number, name, episode_count, first_air_date, last_checked_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(media_item_id, season_number) DO UPDATE SET
                        name = COALESCE(excluded.name, seasons.name),
                        episode_count = CASE WHEN excluded.episode_count > 0 THEN excluded.episode_count ELSE seasons.episode_count END,
                        first_air_date = COALESCE(excluded.first_air_date, seasons.first_air_date),
                        last_checked_at = excluded.last_checked_at
                    """,
                    (
                        media_id,
                        snum,
                        s.get("name") or f"Season {snum}",
                        int(s.get("episode_count") or 0),
                        s.get("air_date"),
                        now,
                    ),
                )
            await conn.commit()
            return dict(row)
