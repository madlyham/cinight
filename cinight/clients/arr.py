from __future__ import annotations

from typing import Any

import httpx


class ArrGuardError(RuntimeError):
    pass


class ArrClient:
    """Guarded Radarr & Sonarr v4 client. Strictly ZERO delete methods exist."""

    def __init__(
        self,
        radarr_url: str,
        radarr_api_key: str,
        radarr_profile_id: int,
        radarr_root_folder: str,
        sonarr_url: str,
        sonarr_api_key: str,
        sonarr_profile_id: int,
        sonarr_root_folder: str,
        http: httpx.AsyncClient,
    ) -> None:
        self.radarr_url = radarr_url.rstrip("/")
        self.radarr_api_key = radarr_api_key
        self.radarr_profile_id = radarr_profile_id
        self.radarr_root_folder = radarr_root_folder
        self.sonarr_url = sonarr_url.rstrip("/")
        self.sonarr_api_key = sonarr_api_key
        self.sonarr_profile_id = sonarr_profile_id
        self.sonarr_root_folder = sonarr_root_folder
        self.http = http

    def _headers(self, api_key: str) -> dict[str, str]:
        return {"X-Api-Key": api_key, "Accept": "application/json", "Content-Type": "application/json"}

    async def get_free_disk_gb(self, is_movie: bool) -> float:
        base = self.radarr_url if is_movie else self.sonarr_url
        key = self.radarr_api_key if is_movie else self.sonarr_api_key
        target_root = self.radarr_root_folder if is_movie else self.sonarr_root_folder
        resp = await self.http.get(f"{base}/api/v3/rootfolder", headers=self._headers(key), timeout=10.0)
        resp.raise_for_status()
        folders = resp.json() or []
        match = next((f for f in folders if f.get("path") == target_root), None)
        if not match:
            raise ArrGuardError(f"Configured root folder {target_root} not found in {'Radarr' if is_movie else 'Sonarr'}")
        free_bytes = int(match.get("freeSpace") or 0)
        return free_bytes / (1024**3)

    async def verify_quality_profile(self, is_movie: bool) -> None:
        base = self.radarr_url if is_movie else self.sonarr_url
        key = self.radarr_api_key if is_movie else self.sonarr_api_key
        pid = self.radarr_profile_id if is_movie else self.sonarr_profile_id
        resp = await self.http.get(f"{base}/api/v3/qualityprofile", headers=self._headers(key), timeout=10.0)
        resp.raise_for_status()
        profiles = resp.json() or []
        if not any(int(p.get("id", -1)) == pid for p in profiles):
            raise ArrGuardError(f"Configured qualityProfileId={pid} missing in {'Radarr' if is_movie else 'Sonarr'}")

    async def add_and_search_movie(self, tmdb_id: int) -> int:
        headers = self._headers(self.radarr_api_key)
        # Lookup-first prevents 400 collision if movie already exists in Radarr
        existing_resp = await self.http.get(
            f"{self.radarr_url}/api/v3/movie",
            params={"tmdbId": tmdb_id},
            headers=headers,
            timeout=15.0,
        )
        existing_resp.raise_for_status()
        existing_list = existing_resp.json() or []
        if existing_list:
            movie = existing_list[0]
            movie_id = int(movie["id"])
            if not movie.get("monitored") or int(movie.get("qualityProfileId", 0)) != self.radarr_profile_id:
                movie["monitored"] = True
                movie["qualityProfileId"] = self.radarr_profile_id
                put_r = await self.http.put(
                    f"{self.radarr_url}/api/v3/movie/{movie_id}",
                    json=movie,
                    headers=headers,
                    timeout=15.0,
                )
                put_r.raise_for_status()
            cmd = await self.http.post(
                f"{self.radarr_url}/api/v3/command",
                json={"name": "MoviesSearch", "movieIds": [movie_id]},
                headers=headers,
                timeout=20.0,
            )
            cmd.raise_for_status()
            return movie_id

        lk = await self.http.get(
            f"{self.radarr_url}/api/v3/movie/lookup/tmdb",
            params={"tmdbId": tmdb_id},
            headers=headers,
            timeout=15.0,
        )
        lk.raise_for_status()
        payload = lk.json()
        payload["qualityProfileId"] = self.radarr_profile_id
        payload["rootFolderPath"] = self.radarr_root_folder
        payload["monitored"] = True
        payload["minimumAvailability"] = "released"
        payload["addOptions"] = {"searchForMovie": True}

        add_r = await self.http.post(
            f"{self.radarr_url}/api/v3/movie",
            json=payload,
            headers=headers,
            timeout=25.0,
        )
        add_r.raise_for_status()
        return int(add_r.json()["id"])

    async def add_and_search_tv_season(self, tvdb_id: int, season_number: int) -> int:
        """Sonarr Anti-Sneak Guard: ONLY the single approved finished season is monitored & searched."""
        headers = self._headers(self.sonarr_api_key)
        existing_resp = await self.http.get(
            f"{self.sonarr_url}/api/v3/series",
            params={"tvdbId": tvdb_id},
            headers=headers,
            timeout=15.0,
        )
        existing_resp.raise_for_status()
        existing_list = existing_resp.json() or []

        if existing_list:
            series = existing_list[0]
            series_id = int(series["id"])
            series["monitored"] = True
            series["qualityProfileId"] = self.sonarr_profile_id
            for s in series.get("seasons") or []:
                if int(s.get("seasonNumber", -1)) == season_number:
                    s["monitored"] = True
            put_r = await self.http.put(
                f"{self.sonarr_url}/api/v3/series/{series_id}",
                json=series,
                headers=headers,
                timeout=15.0,
            )
            put_r.raise_for_status()
        else:
            lk = await self.http.get(
                f"{self.sonarr_url}/api/v3/series/lookup",
                params={"term": f"tvdb:{tvdb_id}"},
                headers=headers,
                timeout=15.0,
            )
            lk.raise_for_status()
            candidates = lk.json() or []
            if not candidates:
                raise ArrGuardError(f"Sonarr could not find TVDB ID {tvdb_id}")
            series = candidates[0]
            series["qualityProfileId"] = self.sonarr_profile_id
            series["rootFolderPath"] = self.sonarr_root_folder
            series["monitored"] = True
            series["seasonFolder"] = True
            # Anti-Sneak Guard: ALL seasons monitored=False EXCEPT requested finished season
            for s in series.get("seasons") or []:
                s["monitored"] = int(s.get("seasonNumber", -1)) == season_number
            series["addOptions"] = {
                "searchForMissingEpisodes": False,
                "searchForCutoffUnmetEpisodes": False,
            }
            add_r = await self.http.post(
                f"{self.sonarr_url}/api/v3/series",
                json=series,
                headers=headers,
                timeout=25.0,
            )
            add_r.raise_for_status()
            series_id = int(add_r.json()["id"])

        # Trigger explicit SeasonSearch for ONLY the approved season
        cmd = await self.http.post(
            f"{self.sonarr_url}/api/v3/command",
            json={"name": "SeasonSearch", "seriesId": series_id, "seasonNumber": season_number},
            headers=headers,
            timeout=25.0,
        )
        cmd.raise_for_status()
        return series_id

    async def get_queue_warnings(self, is_movie: bool, arr_external_id: int) -> list[str]:
        base = self.radarr_url if is_movie else self.sonarr_url
        key = self.radarr_api_key if is_movie else self.sonarr_api_key
        id_field = "movieId" if is_movie else "seriesId"
        resp = await self.http.get(
            f"{base}/api/v3/queue",
            params={"pageSize": 100},
            headers=self._headers(key),
            timeout=10.0,
        )
        resp.raise_for_status()
        records = (resp.json() or {}).get("records") or []
        warnings: list[str] = []
        for rec in records:
            if int(rec.get(id_field) or -1) != arr_external_id:
                continue
            if rec.get("trackedDownloadStatus") in ("warning", "error"):
                for msg in rec.get("statusMessages") or []:
                    title = msg.get("title") or ""
                    if title:
                        warnings.append(title)
        return warnings
