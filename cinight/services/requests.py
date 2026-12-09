from __future__ import annotations

import asyncio
from datetime import date
import json
from typing import Any

from cinight.clients.arr import ArrClient, ArrGuardError
from cinight.clients.tmdb import TMDBClient
from cinight.config import Settings, utc_now_iso
from cinight.db import Database
from cinight.services.firewall import TropeFirewallService
from cinight.services.radar import RadarService


class RequestService:
    def __init__(
        self,
        db: Database,
        tmdb: TMDBClient,
        radar: RadarService,
        firewall: TropeFirewallService,
        arr: ArrClient,
        settings: Settings,
    ) -> None:
        self.db = db
        self.tmdb = tmdb
        self.radar = radar
        self.firewall = firewall
        self.arr = arr
        self.settings = settings
        self._queue: asyncio.Queue[int] = asyncio.Queue()
        self._worker_lock = asyncio.Lock()

    def _hydrate_row(self, row: dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["trope_flags"] = json.loads(d.pop("trope_flags_json", "[]") or "[]")
        d["rubric_match"] = json.loads(d.pop("rubric_match_json", "{}") or "{}")
        return d

    async def recover_orphaned_searching(self) -> int:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                UPDATE pitch_requests
                SET status = 'failed',
                    error_message = 'Interrupted by server restart — click Retry',
                    updated_at = ?
                WHERE status = 'approved_searching'
                """,
                (now,),
            )
            await conn.commit()
            return cur.rowcount

    async def create_request(
        self,
        *,
        user_id: int,
        is_admin: bool,
        media_type: str,
        tmdb_id: int,
        season_number: int,
        origin: str = "ui",
        pacing_vibe: str | None = None,
        why_youll_bite: str | None = None,
        user_note: str | None = None,
    ) -> dict[str, Any]:
        if media_type not in ("movie", "series"):
            raise ValueError("media_type must be 'movie' or 'series'")
        if media_type == "movie":
            season_number = 0
        elif int(season_number) < 1:
            raise ValueError("TV series requests require season_number >= 1")

        media = await self.tmdb.ensure_media_item(self.db, media_type, int(tmdb_id))
        media_item_id = int(media["id"])

        # 1. Check if already in Jellyfin library
        if media_type == "movie" and media.get("in_jellyfin_library"):
            return {"outcome": "already_in_library", "title": media["title"], "season_number": 0}
        if media_type == "series":
            async with self.db.connect() as conn:
                srow = await (
                    await conn.execute(
                        "SELECT in_jellyfin_library FROM seasons WHERE media_item_id = ? AND season_number = ?",
                        (media_item_id, season_number),
                    )
                ).fetchone()
                if srow and srow["in_jellyfin_library"]:
                    return {"outcome": "already_in_library", "title": media["title"], "season_number": season_number}

        # 2. Check household-wide active duplicate
        async with self.db.connect() as conn:
            dup = await (
                await conn.execute(
                    """
                    SELECT p.*, m.title, m.media_type, m.tmdb_id, m.release_year, m.runtime_minutes, m.poster_path
                    FROM pitch_requests p
                    JOIN media_items m ON m.id = p.media_item_id
                    WHERE p.media_item_id = ? AND p.season_number = ?
                      AND p.status IN ('waiting_for_finale', 'pending_approval', 'approved_searching', 'downloading')
                    """,
                    (media_item_id, season_number),
                )
            ).fetchone()
            if dup:
                out = self._hydrate_row(dict(dup))
                out["outcome"] = "duplicate_request"
                return out

        # 3. Movie Digital Release Gate / TV Season-Complete Airing Gate
        target_status = "pending_approval"
        season_info: dict[str, Any] | None = None
        if media_type == "movie":
            dig_date = media.get("digital_release_date")
            if dig_date:
                try:
                    if date.fromisoformat(str(dig_date)[:10]) > date.today():
                        return {
                            "outcome": "unreleased",
                            "title": media["title"],
                            "digital_release_date": dig_date,
                            "message": f"{media['title']} is not digitally released yet (est. {dig_date}).",
                        }
                except ValueError:
                    pass
        else:
            season_info = await self.radar.refresh_season_status(media_item_id, int(tmdb_id), int(season_number))
            if season_info["airing_status"] != "finished_airing":
                target_status = "waiting_for_finale"

        # 4. Run Trope Firewall (TMDB keywords + cached DTDD)
        scan = await self.firewall.scan_media_for_user(user_id, media)
        vibe = (pacing_vibe or ", ".join(json.loads(media.get("genres_json") or "[]")[:3]) or "Feature")[:80]
        why = (why_youll_bite or "").strip()[:240] or None
        note = (user_note or "").strip()[:200] or None
        now = utc_now_iso()

        # 5. Atomic per-user quota check + insert
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            if not is_admin:
                if target_status == "waiting_for_finale":
                    cnt = (
                        await (
                            await conn.execute(
                                "SELECT COUNT(*) FROM pitch_requests WHERE user_id = ? AND status = 'waiting_for_finale'",
                                (user_id,),
                            )
                        ).fetchone()
                    )[0]
                    if cnt >= self.settings.max_watchlist_requests_per_user:
                        await conn.execute("ROLLBACK")
                        return {"outcome": "quota_exceeded", "message": "Finale watchlist limit reached."}
                else:
                    cnt = (
                        await (
                            await conn.execute(
                                """
                                SELECT COUNT(*) FROM pitch_requests
                                WHERE user_id = ? AND status IN ('pending_approval', 'approved_searching', 'downloading')
                                """,
                                (user_id,),
                            )
                        ).fetchone()
                    )[0]
                    if cnt >= self.settings.max_pending_requests_per_user:
                        await conn.execute("ROLLBACK")
                        return {"outcome": "quota_exceeded", "message": "Open download request limit reached (max 5)."}

            # Upgrade an existing 'pitched' card for this user if present
            pitched = await (
                await conn.execute(
                    """
                    SELECT id FROM pitch_requests
                    WHERE user_id = ? AND media_item_id = ? AND season_number = ? AND status = 'pitched'
                    """,
                    (user_id, media_item_id, season_number),
                )
            ).fetchone()
            if pitched:
                req_id = int(pitched["id"])
                await conn.execute(
                    """
                    UPDATE pitch_requests
                    SET status = ?, origin = ?, pacing_vibe = COALESCE(?, pacing_vibe),
                        why_youll_bite = COALESCE(?, why_youll_bite),
                        rubric_match_json = ?, trope_scan_status = ?, trope_flags_json = ?,
                        user_note = COALESCE(?, user_note), updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        target_status,
                        origin,
                        vibe,
                        why,
                        json.dumps(scan["rubric_match"]),
                        scan["trope_scan_status"],
                        json.dumps(scan["trope_flags"]),
                        note,
                        now,
                        req_id,
                    ),
                )
            else:
                cur = await conn.execute(
                    """
                    INSERT INTO pitch_requests(
                        user_id, media_item_id, season_number, status, origin,
                        pacing_vibe, why_youll_bite, rubric_match_json,
                        trope_scan_status, trope_flags_json, user_note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        media_item_id,
                        season_number,
                        target_status,
                        origin,
                        vibe,
                        why,
                        json.dumps(scan["rubric_match"]),
                        scan["trope_scan_status"],
                        json.dumps(scan["trope_flags"]),
                        note,
                        now,
                        now,
                    ),
                )
                req_id = int(cur.lastrowid)

            row = await (
                await conn.execute(
                    """
                    SELECT p.*, m.title, m.media_type, m.tmdb_id, m.release_year, m.runtime_minutes, m.poster_path,
                           u.username AS requester_username
                    FROM pitch_requests p
                    JOIN media_items m ON m.id = p.media_item_id
                    JOIN users u ON u.id = p.user_id
                    WHERE p.id = ?
                    """,
                    (req_id,),
                )
            ).fetchone()
            await conn.commit()

        out = self._hydrate_row(dict(row))
        out["outcome"] = target_status
        if season_info:
            out["season_info"] = season_info
        return out

    async def approve_request(self, admin_user_id: int, request_id: int) -> bool:
        """Atomic SQL CAS: prevents double-approve race conditions."""
        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                """
                UPDATE pitch_requests
                SET status = 'approved_searching',
                    reviewed_by_user_id = ?,
                    reviewed_at = ?,
                    error_message = NULL,
                    updated_at = ?
                WHERE id = ? AND status = 'pending_approval'
                """,
                (admin_user_id, now, now, request_id),
            )
            await conn.commit()
            if cur.rowcount != 1:
                return False
        await self._queue.put(request_id)
        return True

    async def retry_request(self, admin_user_id: int, request_id: int) -> bool:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                """
                UPDATE pitch_requests
                SET status = 'approved_searching',
                    reviewed_by_user_id = ?,
                    reviewed_at = ?,
                    error_message = NULL,
                    updated_at = ?
                WHERE id = ? AND status = 'failed'
                """,
                (admin_user_id, now, now, request_id),
            )
            await conn.commit()
            if cur.rowcount != 1:
                return False
        await self._queue.put(request_id)
        return True

    async def reject_request(self, admin_user_id: int, request_id: int, admin_note: str | None = None) -> bool:
        now = utc_now_iso()
        note = (admin_note or "").strip()[:240] or None
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                UPDATE pitch_requests
                SET status = 'rejected',
                    reviewed_by_user_id = ?,
                    reviewed_at = ?,
                    admin_note = ?,
                    updated_at = ?
                WHERE id = ? AND status IN ('pending_approval', 'waiting_for_finale', 'failed')
                """,
                (admin_user_id, now, note, now, request_id),
            )
            await conn.commit()
            return cur.rowcount == 1

    async def cancel_request(self, user_id: int, request_id: int) -> bool:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                UPDATE pitch_requests
                SET status = 'cancelled', updated_at = ?
                WHERE id = ? AND user_id = ? AND status IN ('waiting_for_finale', 'pending_approval')
                """,
                (now, request_id, user_id),
            )
            await conn.commit()
            return cur.rowcount == 1

    async def process_next_approved_item(self) -> bool:
        """Process one approved item under serialized lock (prevents parallel Prowlarr/FlareSolverr flood)."""
        try:
            request_id = self._queue.get_nowait()
        except asyncio.QueueEmpty:
            return False

        async with self._worker_lock:
            await self._execute_approved_request(request_id)
        self._queue.task_done()
        return True

    async def run_worker_forever(self) -> None:
        while True:
            request_id = await self._queue.get()
            try:
                async with self._worker_lock:
                    await self._execute_approved_request(request_id)
            except Exception:
                pass
            finally:
                self._queue.task_done()

    async def _execute_approved_request(self, request_id: int) -> None:
        async with self.db.connect() as conn:
            row = await (
                await conn.execute(
                    """
                    SELECT p.*, m.media_type, m.tmdb_id, m.tvdb_id, m.title
                    FROM pitch_requests p
                    JOIN media_items m ON m.id = p.media_item_id
                    WHERE p.id = ?
                    """,
                    (request_id,),
                )
            ).fetchone()
        if not row or row["status"] != "approved_searching":
            return

        is_movie = row["media_type"] == "movie"
        now = utc_now_iso()
        try:
            # 1. Pre-flight disk floor + quality profile verification
            free_gb = await self.arr.get_free_disk_gb(is_movie)
            if free_gb < float(self.settings.min_free_disk_gb):
                raise ArrGuardError(
                    f"Low disk space: {free_gb:.1f} GB free (minimum floor is {self.settings.min_free_disk_gb} GB)"
                )
            await self.arr.verify_quality_profile(is_movie)

            # 2. Dispatch to Radarr or Sonarr
            if is_movie:
                ext_id = await self.arr.add_and_search_movie(int(row["tmdb_id"]))
            else:
                # Re-verify season-complete airing gate
                season_num = int(row["season_number"])
                async with self.db.connect() as conn:
                    srow = await (
                        await conn.execute(
                            "SELECT airing_status FROM seasons WHERE media_item_id = ? AND season_number = ?",
                            (row["media_item_id"], season_num),
                        )
                    ).fetchone()
                if not srow or srow["airing_status"] != "finished_airing":
                    raise ArrGuardError(f"Season {season_num} has not finished airing yet")

                tvdb_id = row["tvdb_id"]
                if not tvdb_id:
                    refreshed = await self.tmdb.ensure_media_item(self.db, "series", int(row["tmdb_id"]), force_refresh=True)
                    tvdb_id = refreshed.get("tvdb_id")
                if not tvdb_id:
                    raise ArrGuardError(f"Cannot add {row['title']} to Sonarr: TMDB has no TVDB ID")
                ext_id = await self.arr.add_and_search_tv_season(int(tvdb_id), season_num)

            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    UPDATE pitch_requests
                    SET status = 'downloading', arr_external_id = ?, error_message = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (ext_id, now, request_id),
                )
                await conn.commit()
        except Exception as exc:
            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    UPDATE pitch_requests
                    SET status = 'failed', error_message = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (str(exc)[:400], now, request_id),
                )
                await conn.commit()

    async def list_requests_for_user(self, user_id: int) -> dict[str, Any]:
        sql = """
            SELECT p.*, m.title, m.media_type, m.tmdb_id, m.release_year, m.runtime_minutes, m.poster_path,
                   u.username AS requester_username, s.aired_episode_count, s.episode_count, s.finale_air_date
            FROM pitch_requests p
            JOIN media_items m ON m.id = p.media_item_id
            JOIN users u ON u.id = p.user_id
            LEFT JOIN seasons s ON s.media_item_id = m.id AND s.season_number = p.season_number
            WHERE {where}
            ORDER BY p.created_at DESC
            LIMIT 100
        """
        async with self.db.connect() as conn:
            own = [
                self._hydrate_row(dict(r))
                for r in await (
                    await conn.execute(sql.format(where="p.user_id = ? AND p.status != 'pitched'"), (user_id,))
                ).fetchall()
            ]
            household_active = [
                self._hydrate_row(dict(r))
                for r in await (
                    await conn.execute(
                        sql.format(
                            where="p.user_id != ? AND p.status IN ('waiting_for_finale', 'pending_approval', 'approved_searching', 'downloading')"
                        ),
                        (user_id,),
                    )
                ).fetchall()
            ]
        return {"own": own, "household_active": household_active}

    async def list_all_for_admin(self) -> dict[str, Any]:
        async with self.db.connect() as conn:
            rows = [
                self._hydrate_row(dict(r))
                for r in await (
                    await conn.execute(
                        """
                        SELECT p.*, m.title, m.media_type, m.tmdb_id, m.release_year, m.runtime_minutes, m.poster_path,
                               u.username AS requester_username, s.aired_episode_count, s.episode_count, s.finale_air_date
                        FROM pitch_requests p
                        JOIN media_items m ON m.id = p.media_item_id
                        JOIN users u ON u.id = p.user_id
                        LEFT JOIN seasons s ON s.media_item_id = m.id AND s.season_number = p.season_number
                        WHERE p.status != 'pitched'
                        ORDER BY
                            CASE p.status
                                WHEN 'pending_approval' THEN 0
                                WHEN 'approved_searching' THEN 1
                                WHEN 'downloading' THEN 2
                                WHEN 'failed' THEN 3
                                WHEN 'waiting_for_finale' THEN 4
                                ELSE 5
                            END,
                            p.created_at DESC
                        LIMIT 150
                        """
                    )
                ).fetchall()
            ]
        disk_free_gb: float | None = None
        try:
            disk_free_gb = round(await self.arr.get_free_disk_gb(is_movie=True), 1)
        except Exception:
            pass
        return {"requests": rows, "disk_free_gb": disk_free_gb}
