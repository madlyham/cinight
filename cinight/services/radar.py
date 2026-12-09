from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from cinight.clients.tmdb import TMDBClient
from cinight.config import Settings, utc_now_iso
from cinight.db import Database


def classify_season_airing_status(
    *,
    series_status: str | None,
    in_production: bool,
    next_episode_to_air: dict[str, Any] | None,
    season_number: int,
    episodes: list[dict[str, Any]],
    today_utc: date | None = None,
    buffer_days: int = 2,
) -> str:
    today = today_utc or date.today()
    if not episodes:
        return "announced"

    air_dates: list[date | None] = []
    for ep in episodes:
        raw = ep.get("air_date")
        if raw and len(str(raw)) >= 10:
            try:
                air_dates.append(date.fromisoformat(str(raw)[:10]))
            except ValueError:
                air_dates.append(None)
        else:
            air_dates.append(None)

    valid_dates = [d for d in air_dates if d is not None]
    if not valid_dates:
        return "announced"

    first_air = min(valid_dates)
    if first_air > today:
        return "announced"

    # Any missing or future episode air date means still airing
    if any(d is None or d > today for d in air_dates):
        return "airing"

    if next_episode_to_air and int(next_episode_to_air.get("season_number") or -1) == season_number:
        return "airing"

    max_air = max(valid_dates)
    last_ep = max(episodes, key=lambda e: int(e.get("episode_number") or 0))
    last_type = (last_ep.get("episode_type") or "").lower()
    status_norm = (series_status or "").strip()

    finale_confirmed = (
        last_type == "finale"
        or status_norm in ("Ended", "Canceled")
        or (not in_production)
    )

    if finale_confirmed and max_air <= (today - timedelta(days=buffer_days)):
        return "finished_airing"
    if (not finale_confirmed) and max_air <= (today - timedelta(days=14)):
        return "finished_airing"
    return "airing"


class RadarService:
    def __init__(self, db: Database, tmdb: TMDBClient, settings: Settings) -> None:
        self.db = db
        self.tmdb = tmdb
        self.settings = settings
        self.last_sync_at: str | None = None

    async def refresh_season_status(self, media_item_id: int, tmdb_id: int, season_number: int) -> dict[str, Any]:
        tv_raw = await self.tmdb.get_tv(tmdb_id)
        season_raw = await self.tmdb.get_tv_season(tmdb_id, season_number)
        episodes = season_raw.get("episodes") or []
        today = date.today()

        airing_status = classify_season_airing_status(
            series_status=tv_raw.get("status"),
            in_production=bool(tv_raw.get("in_production")),
            next_episode_to_air=tv_raw.get("next_episode_to_air"),
            season_number=season_number,
            episodes=episodes,
            today_utc=today,
            buffer_days=self.settings.finale_buffer_days,
        )

        aired_count = 0
        valid_dates: list[str] = []
        for ep in episodes:
            ad = ep.get("air_date")
            if ad and len(str(ad)) >= 10:
                ad_str = str(ad)[:10]
                valid_dates.append(ad_str)
                try:
                    if date.fromisoformat(ad_str) <= today:
                        aired_count += 1
                except ValueError:
                    pass
        first_air = min(valid_dates) if valid_dates else None
        finale_air = max(valid_dates) if valid_dates else None
        last_ep = max(episodes, key=lambda e: int(e.get("episode_number") or 0)) if episodes else {}
        last_type = last_ep.get("episode_type")
        now = utc_now_iso()

        async with self.db.connect() as conn:
            await conn.execute(
                """
                UPDATE media_items
                SET series_status = ?, in_production = ?, metadata_updated_at = ?
                WHERE id = ?
                """,
                (tv_raw.get("status"), 1 if tv_raw.get("in_production") else 0, now, media_item_id),
            )
            await conn.execute(
                """
                INSERT INTO seasons(
                    media_item_id, season_number, name, episode_count, aired_episode_count,
                    first_air_date, finale_air_date, last_episode_type, airing_status, last_checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(media_item_id, season_number) DO UPDATE SET
                    name = COALESCE(excluded.name, seasons.name),
                    episode_count = excluded.episode_count,
                    aired_episode_count = excluded.aired_episode_count,
                    first_air_date = COALESCE(excluded.first_air_date, seasons.first_air_date),
                    finale_air_date = excluded.finale_air_date,
                    last_episode_type = excluded.last_episode_type,
                    airing_status = excluded.airing_status,
                    last_checked_at = excluded.last_checked_at
                """,
                (
                    media_item_id,
                    season_number,
                    season_raw.get("name") or f"Season {season_number}",
                    len(episodes),
                    aired_count,
                    first_air,
                    finale_air,
                    last_type,
                    airing_status,
                    now,
                ),
            )
            await conn.commit()

        return {
            "season_number": season_number,
            "episode_count": len(episodes),
            "aired_episode_count": aired_count,
            "first_air_date": first_air,
            "finale_air_date": finale_air,
            "airing_status": airing_status,
        }

    async def refresh_ongoing_series(self) -> int:
        """Daily radar sweep: update airing seasons and promote finished waiting_for_finale requests."""
        promoted = 0
        async with self.db.connect() as conn:
            targets = await (
                await conn.execute(
                    """
                    SELECT DISTINCT m.id AS media_item_id, m.tmdb_id, s.season_number
                    FROM media_items m
                    JOIN seasons s ON s.media_item_id = m.id
                    LEFT JOIN pitch_requests p
                        ON p.media_item_id = m.id AND p.season_number = s.season_number
                       AND p.status = 'waiting_for_finale'
                    WHERE m.media_type = 'series'
                      AND (
                          p.id IS NOT NULL
                          OR m.series_status IN ('Returning Series', 'In Production', 'Planned')
                      )
                    """
                )
            ).fetchall()

        now = utc_now_iso()
        for t in targets:
            try:
                info = await self.refresh_season_status(t["media_item_id"], t["tmdb_id"], t["season_number"])
            except Exception:
                continue
            if info["airing_status"] == "finished_airing":
                async with self.db.connect() as conn:
                    cur = await conn.execute(
                        """
                        UPDATE pitch_requests
                        SET status = 'pending_approval', updated_at = ?
                        WHERE media_item_id = ? AND season_number = ? AND status = 'waiting_for_finale'
                        """,
                        (now, t["media_item_id"], t["season_number"]),
                    )
                    promoted += cur.rowcount
                    await conn.commit()

        self.last_sync_at = now
        return promoted

    async def get_user_radar(self, user_id: int) -> dict[str, Any]:
        async with self.db.connect() as conn:
            mid_watch = [
                dict(r)
                for r in await (
                    await conn.execute(
                        """
                        SELECT m.id AS media_item_id, m.tmdb_id, m.title, m.poster_path,
                               uwp.season_number, uwp.watched_episodes,
                               COALESCE(s.episode_count, uwp.watched_episodes) AS episode_count,
                               uwp.last_watched_at
                        FROM user_watch_progress uwp
                        JOIN media_items m ON m.id = uwp.media_item_id
                        LEFT JOIN seasons s
                          ON s.media_item_id = m.id AND s.season_number = uwp.season_number
                        WHERE uwp.user_id = ? AND m.media_type = 'series'
                          AND uwp.is_completed = 0 AND uwp.dropped_flag = 0 AND uwp.watched_episodes > 0
                        ORDER BY uwp.last_watched_at DESC
                        """,
                        (user_id,),
                    )
                ).fetchall()
            ]

            waiting = [
                dict(r)
                for r in await (
                    await conn.execute(
                        """
                        SELECT p.id AS request_id, m.id AS media_item_id, m.tmdb_id, m.title, m.poster_path,
                               p.season_number, s.aired_episode_count, s.episode_count,
                               s.finale_air_date, s.airing_status, p.status
                        FROM pitch_requests p
                        JOIN media_items m ON m.id = p.media_item_id
                        LEFT JOIN seasons s
                          ON s.media_item_id = m.id AND s.season_number = p.season_number
                        WHERE p.status = 'waiting_for_finale' AND p.user_id = ?
                        ORDER BY s.finale_air_date ASC NULLS LAST
                        """,
                        (user_id,),
                    )
                ).fetchall()
            ]

            ready_to_binge = [
                dict(r)
                for r in await (
                    await conn.execute(
                        """
                        SELECT DISTINCT m.id AS media_item_id, m.tmdb_id, m.title, m.poster_path,
                               s.season_number, s.episode_count, s.finale_air_date, s.in_jellyfin_library
                        FROM seasons s
                        JOIN media_items m ON m.id = s.media_item_id
                        JOIN user_watch_progress prev
                          ON prev.media_item_id = m.id AND prev.user_id = ? AND prev.season_number < s.season_number
                         AND prev.dropped_flag = 0
                        LEFT JOIN user_watch_progress cur_w
                          ON cur_w.media_item_id = m.id AND cur_w.user_id = ? AND cur_w.season_number = s.season_number
                        LEFT JOIN pitch_requests req
                          ON req.media_item_id = m.id AND req.season_number = s.season_number
                         AND req.status IN ('waiting_for_finale', 'pending_approval', 'approved_searching', 'downloading')
                        WHERE s.airing_status = 'finished_airing'
                          AND s.in_jellyfin_library = 0
                          AND cur_w.id IS NULL
                          AND req.id IS NULL
                        ORDER BY s.finale_air_date DESC
                        """,
                        (user_id, user_id),
                    )
                ).fetchall()
            ]
        return {"mid_watch": mid_watch, "waiting_for_finale": waiting, "ready_to_binge": ready_to_binge}
