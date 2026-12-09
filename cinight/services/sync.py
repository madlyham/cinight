from __future__ import annotations

from collections import defaultdict
from typing import Any

from cinight.clients.arr import ArrClient
from cinight.clients.jellyfin import JellyfinClient
from cinight.clients.tmdb import TMDBClient
from cinight.config import utc_now_iso
from cinight.db import Database


def _parse_int_provider(provider_ids: dict[str, Any] | None, key: str) -> int | None:
    if not provider_ids:
        return None
    val = provider_ids.get(key) or provider_ids.get(key.lower()) or provider_ids.get(key.upper())
    if val is None:
        return None
    s = str(val).strip()
    return int(s) if s.isdigit() else None


class SyncService:
    def __init__(self, db: Database, jellyfin: JellyfinClient, tmdb: TMDBClient, arr: ArrClient) -> None:
        self.db = db
        self.jellyfin = jellyfin
        self.tmdb = tmdb
        self.arr = arr
        self.last_jellyfin_sync_at: str | None = None
        self.last_error: str | None = None

    async def sync_jellyfin_once(self) -> dict[str, int]:
        """Read-only Jellyfin sync: users, library presence, and permanent per-user watch vault."""
        now = utc_now_iso()
        live_since = (await self.db.get_meta("app_live_since")) or now

        # 1. Fetch ALL library data cleanly BEFORE reconciling library presence flags
        jf_users = await self.jellyfin.list_users()
        jf_movies = await self.jellyfin.list_library_items("Movie", "ProviderIds,DateCreated,RunTimeTicks")
        jf_series = await self.jellyfin.list_library_items("Series", "ProviderIds,DateCreated")
        jf_episodes = await self.jellyfin.list_library_items("Episode", "ParentIndexNumber,IndexNumber,SeriesId,DateCreated")

        # Build SeriesId -> TMDB ID map (Episode.ProviderIds does NOT carry parent Series TMDB ID!)
        series_id_to_tmdb: dict[str, int] = {}
        present_movie_tmdbs: set[int] = set()
        present_series_tmdbs: set[int] = set()
        season_ep_counts: dict[tuple[int, int], int] = defaultdict(int)

        # Upsert media_items for library movies & series
        for m in jf_movies:
            tmdb_id = _parse_int_provider(m.get("ProviderIds"), "Tmdb")
            if not tmdb_id:
                continue
            present_movie_tmdbs.add(tmdb_id)
            media = await self.tmdb.ensure_media_item(self.db, "movie", tmdb_id)
            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    UPDATE media_items
                    SET in_jellyfin_library = 1,
                        jellyfin_item_id = ?,
                        jellyfin_added_at = COALESCE(?, jellyfin_added_at)
                    WHERE id = ?
                    """,
                    (str(m.get("Id") or ""), m.get("DateCreated"), media["id"]),
                )
                await conn.commit()

        for s in jf_series:
            tmdb_id = _parse_int_provider(s.get("ProviderIds"), "Tmdb")
            if not tmdb_id:
                continue
            jf_sid = str(s.get("Id") or "")
            if jf_sid:
                series_id_to_tmdb[jf_sid] = tmdb_id
            present_series_tmdbs.add(tmdb_id)
            media = await self.tmdb.ensure_media_item(self.db, "series", tmdb_id)
            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    UPDATE media_items
                    SET in_jellyfin_library = 1,
                        jellyfin_item_id = ?,
                        jellyfin_added_at = COALESCE(?, jellyfin_added_at)
                    WHERE id = ?
                    """,
                    (jf_sid, s.get("DateCreated"), media["id"]),
                )
                await conn.commit()

        for ep in jf_episodes:
            snum = ep.get("ParentIndexNumber")
            # Explicitly skip TV Season 0 (Specials) and null season numbers
            if snum is None or int(snum) <= 0:
                continue
            sid = str(ep.get("SeriesId") or "")
            tmdb_id = series_id_to_tmdb.get(sid)
            if tmdb_id:
                season_ep_counts[(tmdb_id, int(snum))] += 1

        # Reconcile library presence ONLY now that the full fetch succeeded
        async with self.db.connect() as conn:
            all_media = await (await conn.execute("SELECT id, media_type, tmdb_id FROM media_items")).fetchall()
            media_id_by_key = {(r["media_type"], int(r["tmdb_id"])): int(r["id"]) for r in all_media}
            for r in all_media:
                mid = int(r["id"])
                tid = int(r["tmdb_id"])
                if r["media_type"] == "movie" and tid not in present_movie_tmdbs:
                    await conn.execute("UPDATE media_items SET in_jellyfin_library = 0 WHERE id = ?", (mid,))
                elif r["media_type"] == "series" and tid not in present_series_tmdbs:
                    await conn.execute("UPDATE media_items SET in_jellyfin_library = 0 WHERE id = ?", (mid,))
                    await conn.execute("UPDATE seasons SET in_jellyfin_library = 0, jellyfin_episode_count = 0 WHERE media_item_id = ?", (mid,))

            # Update per-season local library episode counts
            for (tmdb_id, snum), count in season_ep_counts.items():
                mid = media_id_by_key.get(("series", tmdb_id))
                if not mid:
                    continue
                await conn.execute(
                    """
                    INSERT INTO seasons(media_item_id, season_number, name, episode_count, in_jellyfin_library, jellyfin_episode_count, last_checked_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(media_item_id, season_number) DO UPDATE SET
                        in_jellyfin_library = 1,
                        jellyfin_episode_count = excluded.jellyfin_episode_count,
                        last_checked_at = excluded.last_checked_at
                    """,
                    (mid, snum, f"Season {snum}", count, count, now),
                )
            await conn.commit()

        # 2. Sync Jellyfin Users (roles + disabled revocation)
        user_id_map: dict[str, int] = {}
        async with self.db.connect() as conn:
            for u in jf_users:
                jf_uid = str(u["Id"])
                uname = str(u.get("Name") or jf_uid)
                pol = u.get("Policy") or {}
                is_admin = 1 if pol.get("IsAdministrator") else 0
                is_disabled = 1 if pol.get("IsDisabled") else 0
                await conn.execute(
                    """
                    INSERT INTO users(jellyfin_user_id, username, is_admin, is_disabled, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(jellyfin_user_id) DO UPDATE SET
                        username = excluded.username,
                        is_admin = excluded.is_admin,
                        is_disabled = excluded.is_disabled
                    """,
                    (jf_uid, uname, is_admin, is_disabled, now),
                )
                urow = await (await conn.execute("SELECT id FROM users WHERE jellyfin_user_id = ?", (jf_uid,))).fetchone()
                uid = int(urow["id"])
                if is_disabled:
                    await conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                else:
                    user_id_map[jf_uid] = uid
            await conn.commit()

        # 3. Sync per-user watches into permanent user_watch_progress
        updated_watches = 0
        for jf_uid, local_uid in user_id_map.items():
            items = await self.jellyfin.list_user_watch_items(jf_uid)

            # Group played episodes per (series_tmdb_id, season_number)
            tv_progress: dict[tuple[int, int], dict[str, Any]] = {}
            for item in items:
                itype = item.get("Type")
                ud = item.get("UserData") or {}
                played = bool(ud.get("Played"))
                ticks = int(ud.get("PlaybackPositionTicks") or 0)
                last_played = ud.get("LastPlayedDate")  # May be None if manually marked played

                if itype == "Movie":
                    tmdb_id = _parse_int_provider(item.get("ProviderIds"), "Tmdb")
                    if not tmdb_id or (not played and ticks <= 0):
                        continue
                    mid = media_id_by_key.get(("movie", tmdb_id))
                    if not mid:
                        media = await self.tmdb.ensure_media_item(self.db, "movie", tmdb_id)
                        mid = int(media["id"])
                        media_id_by_key[("movie", tmdb_id)] = mid
                    runtime_ticks = int(item.get("RunTimeTicks") or 0)
                    pct = 100.0 if played else (round(min(99.0, (ticks / runtime_ticks) * 100.0), 1) if runtime_ticks > 0 else 0.0)
                    await self._upsert_watch(
                        user_id=local_uid,
                        media_item_id=mid,
                        season_number=0,
                        watched_episodes=1 if played else 0,
                        partial_pct=pct,
                        is_completed=played,
                        last_played_date=last_played,
                        live_since=live_since,
                        now=now,
                    )
                    updated_watches += 1
                elif itype == "Episode":
                    snum = item.get("ParentIndexNumber")
                    if snum is None or int(snum) <= 0:
                        continue  # Ignore Season 0 Specials
                    if not played and ticks <= 0:
                        continue
                    sid = str(item.get("SeriesId") or "")
                    tmdb_id = series_id_to_tmdb.get(sid)
                    if not tmdb_id:
                        continue
                    key = (tmdb_id, int(snum))
                    bucket = tv_progress.setdefault(key, {"played_ids": set(), "has_partial": False, "last_played": None})
                    ep_key = str(item.get("Id") or item.get("IndexNumber") or "")
                    if played:
                        bucket["played_ids"].add(ep_key)
                    elif ticks > 0:
                        bucket["has_partial"] = True
                    if last_played:
                        if not bucket["last_played"] or str(last_played) > str(bucket["last_played"]):
                            bucket["last_played"] = str(last_played)

            for (tmdb_id, snum), b in tv_progress.items():
                mid = media_id_by_key.get(("series", tmdb_id))
                if not mid:
                    continue
                watched_cnt = len(b["played_ids"])
                async with self.db.connect() as conn:
                    srow = await (
                        await conn.execute(
                            "SELECT episode_count, aired_episode_count, jellyfin_episode_count FROM seasons WHERE media_item_id = ? AND season_number = ?",
                            (mid, snum),
                        )
                    ).fetchone()
                tmdb_total = int(srow["episode_count"] or 0) if srow else 0
                jf_total = int(srow["jellyfin_episode_count"] or 0) if srow else 0
                denom = tmdb_total if tmdb_total > 0 else max(jf_total, watched_cnt, 1)
                is_comp = watched_cnt >= denom and watched_cnt >= 1
                pct = round(min(100.0, (watched_cnt / denom) * 100.0), 1)
                await self._upsert_watch(
                    user_id=local_uid,
                    media_item_id=mid,
                    season_number=snum,
                    watched_episodes=watched_cnt,
                    partial_pct=pct,
                    is_completed=is_comp,
                    last_played_date=b["last_played"],
                    live_since=live_since,
                    now=now,
                )
                updated_watches += 1

        self.last_jellyfin_sync_at = now
        self.last_error = None
        return {"users": len(user_id_map), "movies": len(present_movie_tmdbs), "series": len(present_series_tmdbs), "watches": updated_watches}

    async def _upsert_watch(
        self,
        *,
        user_id: int,
        media_item_id: int,
        season_number: int,
        watched_episodes: int,
        partial_pct: float,
        is_completed: bool,
        last_played_date: str | None,
        live_since: str,
        now: str,
    ) -> None:
        effective_last = (str(last_played_date)[:19] + "Z") if last_played_date and len(str(last_played_date)) >= 19 else now
        is_recent_completion = bool(
            is_completed and last_played_date is not None and effective_last >= live_since
        )

        async with self.db.connect() as conn:
            prev = await (
                await conn.execute(
                    "SELECT is_completed, completed_at, first_watched_at, last_watched_at FROM user_watch_progress WHERE user_id = ? AND media_item_id = ? AND season_number = ?",
                    (user_id, media_item_id, season_number),
                )
            ).fetchone()

            if prev:
                prev_comp = int(prev["is_completed"]) == 1
                completed_at = prev["completed_at"]
                if is_completed and not prev_comp:
                    completed_at = effective_last if (last_played_date is None or effective_last >= live_since) else None
                elif is_completed and completed_at is None and is_recent_completion:
                    completed_at = effective_last
                best_last = max(prev["last_watched_at"], effective_last) if last_played_date else prev["last_watched_at"]
                await conn.execute(
                    """
                    UPDATE user_watch_progress
                    SET watched_episodes = MAX(watched_episodes, ?),
                        partial_pct = MAX(partial_pct, ?),
                        is_completed = MAX(is_completed, ?),
                        last_watched_at = ?,
                        completed_at = ?
                    WHERE user_id = ? AND media_item_id = ? AND season_number = ?
                    """,
                    (watched_episodes, partial_pct, 1 if is_completed else 0, best_last, completed_at, user_id, media_item_id, season_number),
                )
            else:
                completed_at = effective_last if is_recent_completion else None
                await conn.execute(
                    """
                    INSERT INTO user_watch_progress(
                        user_id, media_item_id, season_number, watched_episodes, partial_pct,
                        is_completed, dropped_flag, prompt_dismissed,
                        first_watched_at, last_watched_at, completed_at, source
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, 'jellyfin_live')
                    """,
                    (
                        user_id,
                        media_item_id,
                        season_number,
                        watched_episodes,
                        partial_pct,
                        1 if is_completed else 0,
                        effective_last,
                        effective_last,
                        completed_at,
                    ),
                )
            await conn.commit()

    async def poll_arr_downloads_once(self) -> int:
        """Surface Radarr/Sonarr queue warnings and transition imported requests to 'imported'."""
        updated = 0
        now = utc_now_iso()
        async with self.db.connect() as conn:
            active = await (
                await conn.execute(
                    """
                    SELECT p.id, p.media_item_id, p.season_number, p.arr_external_id,
                           m.media_type, m.in_jellyfin_library,
                           s.in_jellyfin_library AS season_in_library,
                           s.jellyfin_episode_count, s.episode_count
                    FROM pitch_requests p
                    JOIN media_items m ON m.id = p.media_item_id
                    LEFT JOIN seasons s ON s.media_item_id = m.id AND s.season_number = p.season_number
                    WHERE p.status = 'downloading'
                    """
                )
            ).fetchall()

        for row in active:
            is_movie = row["media_type"] == "movie"
            imported = False
            if is_movie and row["in_jellyfin_library"] == 1:
                imported = True
            elif (not is_movie) and row["season_in_library"] == 1:
                expected = int(row["episode_count"] or 1)
                have = int(row["jellyfin_episode_count"] or 0)
                if have >= max(1, expected):
                    imported = True

            if imported:
                async with self.db.connect() as conn:
                    await conn.execute(
                        "UPDATE pitch_requests SET status = 'imported', error_message = NULL, updated_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                    await conn.commit()
                updated += 1
                continue

            if row["arr_external_id"]:
                try:
                    warns = await self.arr.get_queue_warnings(is_movie, int(row["arr_external_id"]))
                    if warns:
                        async with self.db.connect() as conn:
                            await conn.execute(
                                "UPDATE pitch_requests SET error_message = ?, updated_at = ? WHERE id = ?",
                                ("; ".join(warns)[:400], now, row["id"]),
                            )
                            await conn.commit()
                except Exception:
                    pass
        return updated
